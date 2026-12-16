from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from .core import PipelineError, Transcript, get_secret, read_json, sha256_path, write_json
from .runtime import ffmpeg_command


MAX_DIMENSION = 1080
MAX_BYTES = 100 * 1024
IMAGEKIT_FOLDER = "/investigate-stream-quality"


@dataclass(frozen=True)
class FrameJob:
    utterance_id: str
    position: str
    timestamp: float
    path: Path

    @property
    def key(self) -> str:
        return f"{self.utterance_id}_{self.position}"


def plan_frames(transcript: Transcript, frames_dir: Path) -> list[FrameJob]:
    jobs: list[FrameJob] = []
    for row in transcript.utterances:
        duration = row.end - row.start
        if duration < 10:
            points = [("mid", (row.start + row.end) / 2)]
        elif duration < 15:
            points = [("start", row.start), ("end", row.end)]
        else:
            points = [("start", row.start), ("mid", (row.start + row.end) / 2), ("end", row.end)]
        for position, timestamp in points:
            jobs.append(FrameJob(row.id, position, timestamp, frames_dir / f"{row.id}_{position}.jpg"))
    return jobs


def _ffmpeg() -> list[str]:
    command = ffmpeg_command()
    value = command[0]
    if shutil.which(value) or Path(value).is_file():
        return command
    raise PipelineError("ffmpeg is not installed or discoverable; set FFMPEG_COMMAND or add ffmpeg to PATH")


def extract_frame(job: FrameJob, video: Path) -> None:
    if job.path.exists() and job.path.stat().st_size <= MAX_BYTES:
        try:
            with Image.open(job.path) as image:
                if max(image.size) <= MAX_DIMENSION:
                    return
        except OSError:
            pass
    job.path.parent.mkdir(parents=True, exist_ok=True)
    temporary = job.path.with_suffix(".raw.jpg")
    command = [
        *_ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{job.timestamp:.3f}",
        "-i", str(video), "-frames:v", "1", "-q:v", "2", "-y", str(temporary),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if completed.returncode or not temporary.exists():
        raise PipelineError(f"ffmpeg failed for {job.key}: {completed.stderr[-500:]}")
    try:
        with Image.open(temporary) as source:
            image = source.convert("RGB")
            image.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.Resampling.LANCZOS)
            for quality in (82, 72, 62, 52, 42, 32):
                buffer = io.BytesIO()
                image.save(buffer, format="JPEG", quality=quality, optimize=True)
                if buffer.tell() <= MAX_BYTES:
                    job.path.write_bytes(buffer.getvalue())
                    return
        raise PipelineError(f"Could not compress {job.key} below 100 KB")
    finally:
        temporary.unlink(missing_ok=True)


def upload_frame(job: FrameJob, transcript_id: str) -> dict[str, Any]:
    key = get_secret("IMAGEKIT_PRIVATE_KEY")
    encoded = base64.b64encode(job.path.read_bytes()).decode("ascii")
    body = urllib.parse.urlencode({
        "file": encoded,
        "fileName": f"{transcript_id}_{job.path.name}",
        "folder": f"{IMAGEKIT_FOLDER}/{transcript_id}",
        "useUniqueFileName": "false",
    }).encode("utf-8")
    auth = base64.b64encode(f"{key}:".encode("utf-8")).decode("ascii")
    for attempt in range(1, 6):
        request = urllib.request.Request(
            "https://upload.imagekit.io/api/v1/files/upload", data=body,
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                result = json.loads(response.read().decode("utf-8"))
            if not result.get("url"):
                raise PipelineError(f"ImageKit returned no URL for {job.key}")
            return {
                "utterance_id": job.utterance_id, "position": job.position,
                "timestamp": job.timestamp, "url": result["url"],
                "file_id": result.get("fileId", ""), "bytes": job.path.stat().st_size,
            }
        except (OSError, urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
            if attempt == 5:
                raise PipelineError(f"ImageKit upload failed for {job.key}: {exc}") from exc
            time.sleep(min(2 ** attempt, 15))
    raise PipelineError(f"ImageKit upload failed for {job.key}")


def create_screenshots(
    transcript: Transcript,
    video: Path,
    output_dir: Path,
    force: bool = False,
    *,
    cleanup_video: bool = True,
) -> dict[str, Any]:
    frames_dir = output_dir / "source" / "frames"
    manifest_path = output_dir / "screenshots_manifest.json"
    existing = read_json(manifest_path) if manifest_path.exists() else {}
    jobs = plan_frames(transcript, frames_dir)

    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="frame") as pool:
        futures = [pool.submit(extract_frame, job, video) for job in jobs]
        for future in as_completed(futures):
            future.result()

    missing_frames = [job.key for job in jobs if not job.path.exists() or not job.path.stat().st_size]
    if missing_frames:
        raise PipelineError(f"Frame extraction is incomplete: {', '.join(missing_frames[:10])}")
    write_json(output_dir / "frames_extracted.json", {
        "transcript_id": transcript.transcript_id,
        "frame_count": len(jobs),
        "frames": [job.key for job in jobs],
        "video_sha256": sha256_path(video) if video.exists() else "",
    })
    # The source Drive file is never touched. Only the exact local pipeline MP4
    # is removed, after every planned frame has been validated on disk.  The
    # targeted CTA-VLM stage can defer this cleanup until it has extracted its
    # own evidence frames from the same MP4.
    if cleanup_video and video.exists():
        video.unlink()

    results: dict[str, Any] = {}
    pending: list[FrameJob] = []
    for job in jobs:
        cached = existing.get(job.key)
        if not force and isinstance(cached, dict) and cached.get("url"):
            results[job.key] = cached
        else:
            pending.append(job)

    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="imagekit") as pool:
        futures = {pool.submit(upload_frame, job, transcript.transcript_id): job for job in pending}
        for future in as_completed(futures):
            job = futures[future]
            results[job.key] = future.result()

    expected = {job.key for job in jobs}
    if set(results) != expected or any(not item.get("url") for item in results.values()):
        raise PipelineError("Screenshot manifest is incomplete")
    write_json(manifest_path, results)
    return results


def upload_visual_cta_frames(output_dir: Path, transcript_id: str, force: bool = False) -> dict[str, Any]:
    """Upload the AGY VLM evidence JPEGs once per SHA-256, resumably."""
    visual_path = output_dir / "providers" / "agy_gemini" / "visual_cta_analysis.json"
    visual = read_json(visual_path)
    if visual.get("transcript_id") != transcript_id:
        raise PipelineError("VLM artifact does not match transcript for ImageKit upload")
    manifest_path = output_dir / "visual_cta_imagekit_manifest.json"
    existing = read_json(manifest_path) if manifest_path.exists() else {"frames": {}}
    frames: dict[str, Any] = dict(existing.get("frames") or {})
    jobs: dict[str, FrameJob] = {}
    required_digests: set[str] = set()
    for task in visual.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            frame = Path(str(attempt.get("frame_path") or ""))
            digest = str(attempt.get("frame_sha256") or "")
            if not digest:
                raise PipelineError(f"Missing visual CTA frame hash for {task.get('task_id')}")
            required_digests.add(digest)
            cached = frames.get(digest)
            if not force and isinstance(cached, dict) and cached.get("url"):
                continue
            if not frame.is_file():
                raise PipelineError(f"Missing visual CTA frame for {task.get('task_id')}")
            if sha256_path(frame) != digest:
                raise PipelineError(f"Visual CTA frame hash mismatch for {frame}")
            jobs.setdefault(digest, FrameJob(f"vlm_{digest[:16]}", "frame", float(attempt.get("timestamp_seconds") or 0), frame))
    pending = list(jobs)
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="imagekit-vlm") as pool:
        futures = {pool.submit(upload_frame, jobs[digest], transcript_id): digest for digest in pending}
        for future in as_completed(futures):
            digest = futures[future]
            data = future.result()
            frames[digest] = {"url": data["url"], "file_id": data.get("file_id", ""), "bytes": data.get("bytes", 0), "path": str(jobs[digest].path)}
    if set(frames) < required_digests or any(not frames[digest].get("url") for digest in required_digests):
        raise PipelineError("Visual CTA ImageKit manifest is incomplete")
    result = {"transcript_id": transcript_id, "frames": {digest: frames[digest] for digest in sorted(required_digests)}}
    write_json(manifest_path, result)
    return result
