from __future__ import annotations

import json
import os
import subprocess
import re
import shutil
import time
import random
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .core import PipelineError, Transcript, Utterance, get_environment, get_secret, google_service_account_info, http_json, read_json, sha256_path, write_json
from .operations import log_event
from .runtime import curl_command, state_directory


FIREFLIES_URL = "https://api.fireflies.ai/graphql"
TRANSCRIPT_CACHE_SCHEMA_VERSION = 1
DRIVE_ID_PATTERNS = (
    r"/file/d/([A-Za-z0-9_-]+)",
    r"[?&]id=([A-Za-z0-9_-]+)",
    r"/d/([A-Za-z0-9_-]+)",
)


def extract_drive_file_id(url: str) -> str:
    for pattern in DRIVE_ID_PATTERNS:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{15,}", url.strip()):
        return url.strip()
    raise PipelineError("Google Drive URL does not contain a recognizable file ID")


def _looks_like_media(path: Path, content_type: str) -> bool:
    if not path.exists() or path.stat().st_size < 50_000:
        return False
    if "text/html" in content_type.lower():
        return False
    with path.open("rb") as stream:
        prefix = stream.read(32).lower()
    return b"<html" not in prefix and b"<!doctype" not in prefix


def download_public_drive(file_id: str, destination: Path) -> bool:
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".part")
    url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        # Public Drive endpoints can accept a connection and then stream no
        # bytes indefinitely. Use a short idle timeout, then fall back to the
        # authenticated Drive API which is the reliable path for watched files.
        with urllib.request.urlopen(request, timeout=20) as response, partial.open("wb") as output:
            shutil.copyfileobj(response, output, length=1024 * 1024)
            content_type = response.headers.get("Content-Type", "")
        if not _looks_like_media(partial, content_type):
            partial.unlink(missing_ok=True)
            return False
        partial.replace(destination)
        return True
    except (OSError, urllib.error.URLError, urllib.error.HTTPError):
        partial.unlink(missing_ok=True)
        return False


def get_drive_service():
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google.oauth2.service_account import Credentials as ServiceAccountCredentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise PipelineError("Google Drive dependencies are unavailable") from exc

    scopes = ["https://www.googleapis.com/auth/drive"]
    service_account_info = google_service_account_info()
    if service_account_info:
        credentials = ServiceAccountCredentials.from_service_account_info(
            service_account_info,
            scopes=scopes,
        )
        return build("drive", "v3", credentials=credentials, cache_discovery=False)

    service_account_path = get_environment("GOOGLE_SERVICE_ACCOUNT_JSON_PATH")
    if service_account_path:
        credentials = ServiceAccountCredentials.from_service_account_file(service_account_path, scopes=scopes)
        return build("drive", "v3", credentials=credentials, cache_discovery=False)

    client_path = get_environment("GOOGLE_OAUTH_CLIENT_SECRET_PATH")
    if not client_path:
        raise PipelineError(
            "Google Drive requires GOOGLE_service_account, "
            "GOOGLE_SERVICE_ACCOUNT_JSON_PATH, or GOOGLE_OAUTH_CLIENT_SECRET_PATH"
        )
    token_override = get_environment("GOOGLE_OAUTH_TOKEN_PATH")
    token_path = Path(token_override).expanduser() if token_override else state_directory() / "google-token.json"
    token_dir = token_path.parent
    credentials = None
    if token_path.exists():
        credentials = Credentials.from_authorized_user_file(str(token_path), scopes)
    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            credentials.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(client_path, scopes)
            credentials = flow.run_local_server(port=0)
        token_dir.mkdir(parents=True, exist_ok=True)
        token_path.write_text(credentials.to_json(), encoding="utf-8")

    return build("drive", "v3", credentials=credentials, cache_discovery=False)


def download_oauth_drive(file_id: str, destination: Path) -> None:
    try:
        from google.auth.transport.requests import AuthorizedSession
    except ImportError as exc:
        raise PipelineError("Google Drive dependencies are unavailable") from exc
    service = get_drive_service()
    partial = destination.with_suffix(destination.suffix + ".part")
    destination.parent.mkdir(parents=True, exist_ok=True)
    metadata = service.files().get(fileId=file_id, fields="size", supportsAllDrives=True).execute()
    total = int(metadata.get("size") or 0)
    if total <= 0:
        raise PipelineError("Google Drive did not return a valid file size")
    credentials = getattr(getattr(service, "_http", None), "credentials", None)
    if credentials is None:
        raise PipelineError("Google Drive service has no reusable credentials")
    session = AuthorizedSession(credentials)
    media_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    chunk_size = 1024 * 1024
    with partial.open("ab") as output:
        while output.tell() < total:
            start = output.tell()
            end = min(total - 1, start + chunk_size - 1)
            last_error: Exception | None = None
            for attempt in range(1, 6):
                try:
                    # Buffer one small range completely before writing it. A
                    # streaming response can keep yielding transport heartbeats
                    # without file bytes and evade the socket idle timeout.
                    response = session.get(
                        media_url, headers={"Range": f"bytes={start}-{end}"},
                        stream=False, timeout=(20, 60),
                    )
                    if response.status_code != 206:
                        raise PipelineError(f"Google Drive ranged download returned HTTP {response.status_code}")
                    content_range = str(response.headers.get("Content-Range") or "")
                    if not content_range.startswith(f"bytes {start}-"):
                        raise PipelineError(f"Google Drive returned unexpected Content-Range: {content_range}")
                    block = response.content
                    expected = end - start + 1
                    if len(block) != expected:
                        raise PipelineError(f"Google Drive range size mismatch: {len(block)} != {expected}")
                    output.write(block)
                    output.flush()
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
                    if attempt < 5:
                        time.sleep(min(30.0, 2 ** attempt) + random.uniform(0.0, 1.5))
            if last_error is not None:
                raise PipelineError(f"Google Drive ranged download failed after retries: {last_error}") from last_error
    if partial.stat().st_size != total:
        raise PipelineError(f"Google Drive download size mismatch: {partial.stat().st_size} != {total}")
    if not _looks_like_media(partial, "video/mp4"):
        partial.unlink(missing_ok=True)
        raise PipelineError("OAuth Drive download did not produce a valid media file")
    partial.replace(destination)


def download_oauth_drive_mediaio(file_id: str, destination: Path) -> None:
    """Download through Google's official chunk downloader as a fallback."""
    try:
        from googleapiclient.http import MediaIoBaseDownload
    except ImportError as exc:
        raise PipelineError("Google Drive dependencies are unavailable") from exc
    service = get_drive_service()
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_suffix(destination.suffix + ".mediaio.part")
    partial.unlink(missing_ok=True)
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    with partial.open("wb") as output:
        downloader = MediaIoBaseDownload(output, request, chunksize=8 * 1024 * 1024)
        done = False
        while not done:
            _status, done = downloader.next_chunk(num_retries=5)
    if not _looks_like_media(partial, "video/mp4"):
        partial.unlink(missing_ok=True)
        raise PipelineError("Google Drive MediaIo download did not produce a valid media file")
    partial.replace(destination)
    destination.with_suffix(destination.suffix + ".part").unlink(missing_ok=True)


def upload_controlled_drive_copy(video: Path, title: str) -> dict[str, str]:
    """Upload only a project-owned temporary copy, then grant Fireflies reader access."""
    try:
        from googleapiclient.http import MediaFileUpload
    except ImportError as exc:
        raise PipelineError("Google Drive dependencies are unavailable") from exc
    service = get_drive_service()
    mime = "video/mp4"
    media = MediaFileUpload(str(video), mimetype=mime, resumable=True, chunksize=8 * 1024 * 1024)
    created = service.files().create(
        body={"name": title[:240], "mimeType": mime}, media_body=media,
        fields="id,name",
    ).execute()
    file_id = str(created.get("id") or "")
    if not file_id:
        raise PipelineError("Google Drive did not return ID for temporary media copy")
    try:
        service.permissions().create(
            fileId=file_id, body={"type": "anyone", "role": "reader"}, fields="id",
        ).execute()
        # Do not use Drive's `webContentLink`: for some files it lands on an HTML
        # interstitial even after public sharing. This endpoint was verified to
        # return media bytes and is what Fireflies must receive.
        media_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
        return {"file_id": file_id, "url": media_url, "title": str(created.get("name") or title)}
    except Exception:
        try:
            service.files().delete(fileId=file_id).execute()
        except Exception:
            pass
        raise


def delete_controlled_drive_copy(file_id: str) -> None:
    service = get_drive_service()
    service.files().delete(fileId=file_id).execute()


def verify_direct_media_url(url: str) -> None:
    """Reject a Drive viewer/login page before asking Fireflies to fetch it."""
    request = urllib.request.Request(url, headers={"Range": "bytes=0-64", "User-Agent": "stream-quality/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            content_type = response.headers.get("Content-Type", "").lower()
            prefix = response.read(64).lower()
    except (OSError, urllib.error.HTTPError, urllib.error.URLError) as exc:
        raise PipelineError(f"Controlled Google Drive media URL is not reachable: {exc}") from exc
    if "text/html" in content_type or b"<html" in prefix or b"<!doctype" in prefix:
        raise PipelineError("Controlled Google Drive URL resolves to HTML, not media bytes")


def download_drive(url: str, destination: Path) -> tuple[str, str]:
    file_id = extract_drive_file_id(url)
    if destination.exists() and _looks_like_media(destination, "video/mp4"):
        return file_id, sha256_path(destination)
    partial = destination.with_suffix(destination.suffix + ".part")
    if (partial.exists() and partial.stat().st_size > 0) or not download_public_drive(file_id, destination):
        download_oauth_drive(file_id, destination)
    return file_id, sha256_path(destination)


def fireflies_graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    raw, _ = http_json(
        FIREFLIES_URL,
        {"query": query, "variables": variables},
        {"Authorization": f"Bearer {get_secret('FIREFLIES_API_KEY')}", "Content-Type": "application/json"},
        timeout=120,
        attempts=6,
    )
    if raw.get("errors"):
        raise PipelineError(f"Fireflies GraphQL error: {json.dumps(raw['errors'], ensure_ascii=False)[:1000]}")
    if not isinstance(raw.get("data"), dict):
        raise PipelineError("Fireflies response has no data")
    return raw["data"]


def submit_upload_audio(media_url: str, title: str, client_reference_id: str) -> dict[str, Any]:
    query = """mutation UploadAudio($input: AudioUploadInput) {
      uploadAudio(input: $input) { success title message }
    }"""
    data = fireflies_graphql(query, {"input": {
        "url": media_url,
        "title": title[:256],
        "custom_language": "es",
        "client_reference_id": client_reference_id[:128],
    }})
    result = data.get("uploadAudio")
    if not isinstance(result, dict) or not result.get("success"):
        raise PipelineError(f"Fireflies uploadAudio failed: {result}")
    return result


def create_fireflies_upload_url(video: Path, title: str, language: str = "es") -> dict[str, Any]:
    """Create a direct Fireflies upload session and return its stable meeting ID."""
    query = """mutation CreateUploadUrl($input: CreateUploadUrlInput!) {
      createUploadUrl(input: $input) { upload_url meeting_id expires_at }
    }"""
    data = fireflies_graphql(query, {"input": {
        "content_type": "video/mp4",
        "file_size": video.stat().st_size,
        "title": title[:256],
        "custom_language": language,
    }})
    result = data.get("createUploadUrl")
    if not isinstance(result, dict) or not result.get("upload_url") or not result.get("meeting_id"):
        raise PipelineError(f"Fireflies createUploadUrl returned an incomplete response: {result}")
    return result


def put_fireflies_upload(upload_url: str, video: Path) -> None:
    """Stream a local MP4 to the Fireflies pre-signed URL without loading it into RAM."""
    completed = subprocess.run(
        [*curl_command(), "--fail", "--silent", "--show-error", "--request", "PUT",
         "--header", "Content-Type: video/mp4", "--upload-file", str(video), upload_url],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2 * 60 * 60,
    )
    if completed.returncode:
        # Never include the signed URL in diagnostics.
        raise PipelineError(f"Fireflies direct PUT failed with curl exit {completed.returncode}: {completed.stderr[-500:]}")


def confirm_fireflies_upload(meeting_id: str) -> dict[str, Any]:
    query = """mutation ConfirmUpload($input: ConfirmUploadInput!) {
      confirmUpload(input: $input) { success meeting_id message }
    }"""
    data = fireflies_graphql(query, {"input": {"meeting_id": meeting_id}})
    result = data.get("confirmUpload")
    if not isinstance(result, dict) or not result.get("success"):
        raise PipelineError(f"Fireflies confirmUpload failed for meeting {meeting_id}: {result}")
    returned_id = str(result.get("meeting_id") or meeting_id)
    if returned_id != meeting_id:
        raise PipelineError(f"Fireflies confirmUpload returned a different meeting ID: {returned_id}")
    return result


TRANSCRIPT_QUERY = """query Transcript($id: String!) {
  transcript(id: $id) {
    id title date duration organizer_email participants transcript_url meeting_link is_live
    meeting_info { summary_status }
    sentences {
      index speaker_id speaker_name text raw_text start_time end_time
      ai_filters { task pricing metric question date_and_time text_cleanup sentiment }
    }
    summary {
      gist overview short_summary short_overview bullet_gist shorthand_bullet
      action_items keywords meeting_type topics_discussed transcript_chapters
    }
  }
}"""


RECENT_TRANSCRIPTS_QUERY = """query RecentTranscripts($limit: Int, $skip: Int) {
  transcripts(limit: $limit, skip: $skip) {
    id title date duration transcript_url is_live meeting_info { summary_status }
  }
}"""


def fetch_transcript(transcript_id: str) -> dict[str, Any] | None:
    try:
        return fireflies_graphql(TRANSCRIPT_QUERY, {"id": transcript_id}).get("transcript")
    except PipelineError as exc:
        if "object_not_found" in str(exc):
            return None
        raise


def find_recent_transcript(title: str, submitted_epoch: float) -> dict[str, Any] | None:
    rows = fireflies_graphql(RECENT_TRANSCRIPTS_QUERY, {"limit": 30, "skip": 0}).get("transcripts") or []
    matches = [
        row for row in rows
        # Fireflies rounds/normalizes transcript dates independently from the
        # upload acknowledgement. The title contains Drive ID + SHA-256 and is
        # already unique, so allow a conservative one-hour clock skew.
        if isinstance(row, dict) and row.get("title") == title and float(row.get("date") or 0) / 1000 >= submitted_epoch - 3600
    ]
    return max(matches, key=lambda row: float(row.get("date") or 0), default=None)


def _has_summary(result: dict[str, Any]) -> bool:
    summary = result.get("summary")
    if not isinstance(summary, dict):
        return False
    return any(bool(value) for value in summary.values())


def wait_for_transcript(title: str, submitted_epoch: float, timeout_seconds: int = 120 * 60, poll_seconds: int = 30) -> dict[str, Any]:
    # A resumed poll gets a fresh waiting window. The submission timestamp is
    # still used to identify the existing Fireflies job, never to create one.
    deadline = time.time() + timeout_seconds
    found_id: str | None = None
    last_transport_error = ""
    while time.time() < deadline:
        # The transcript is already submitted and identified by its deterministic
        # title. A temporary DNS, TLS, 429 or service-side error must not discard
        # that durable job or force a duplicate upload. Keep polling until the
        # existing end-to-end deadline instead.
        try:
            if not found_id:
                found = find_recent_transcript(title, submitted_epoch)
                found_id = str(found.get("id")) if found and found.get("id") else None
            result = fetch_transcript(found_id) if found_id else None
        except PipelineError as exc:
            last_transport_error = str(exc)
            time.sleep(poll_seconds)
            continue
        if isinstance(result, dict):
            status = str((result.get("meeting_info") or {}).get("summary_status") or "")
            if status in {"failed", "skipped"}:
                raise PipelineError(f"Fireflies summary status is {status} for transcript {found_id}")
            if isinstance(result.get("sentences"), list) and result["sentences"] and status == "processed":
                if not _has_summary(result):
                    raise PipelineError(f"Fireflies returned processed transcript {found_id} with empty summary")
                return result
        time.sleep(poll_seconds)
    suffix = f"; last transport error: {last_transport_error}" if last_transport_error else ""
    raise PipelineError(f"Fireflies transcript for title {title!r} was not ready within {timeout_seconds} seconds{suffix}")


def normalize_fireflies(raw: dict[str, Any]) -> Transcript:
    sentences = raw.get("sentences")
    if not isinstance(sentences, list) or not sentences:
        raise PipelineError("Fireflies transcript has no sentences")
    utterances: list[Utterance] = []
    for position, sentence in enumerate(sentences, start=1):
        start = float(sentence.get("start_time") or 0)
        end = float(sentence.get("end_time") or start)
        text = str(sentence.get("text") or sentence.get("raw_text") or "").strip()
        raw_text = str(sentence.get("raw_text") or "").strip()
        if not text or end < start:
            raise PipelineError(f"Invalid Fireflies sentence at position {position}")
        utterances.append(Utterance(
            id=f"u{position:04d}", index=position - 1, start=start, end=end,
            speaker=str(sentence.get("speaker_name") or "Speaker"), text=text, raw_text=raw_text,
        ))
    return Transcript(
        transcript_id=str(raw.get("id") or ""), title=str(raw.get("title") or ""),
        date=raw.get("date") or "", duration=float(raw.get("duration") or utterances[-1].end / 60),
        url=str(raw.get("transcript_url") or ""), utterances=utterances,
    )


def _transcript_cache_path(root: Path, drive_file_id: str) -> Path:
    """Return the durable per-Drive-file Fireflies transcript cache path."""
    return root / "cache" / "fireflies_transcripts" / f"{drive_file_id}.json"


def _load_cached_transcript(
    root: Path,
    drive_file_id: str,
    video_sha256: str,
) -> tuple[dict[str, Any], Transcript] | None:
    """Load a matching transcript cache entry, ignoring stale/corrupt entries."""
    path = _transcript_cache_path(root, drive_file_id)
    try:
        entry = read_json(path)
        if not isinstance(entry, dict):
            return None
        if entry.get("schema_version") != TRANSCRIPT_CACHE_SCHEMA_VERSION:
            return None
        if str(entry.get("drive_file_id") or "") != drive_file_id:
            return None
        if str(entry.get("video_sha256") or "") != video_sha256:
            return None
        raw = entry.get("transcript")
        if not isinstance(raw, dict):
            return None
        transcript = normalize_fireflies(raw)
        if not transcript.transcript_id:
            return None
        try:
            os.utime(path, None)
        except OSError:
            # Cache reuse must not fail merely because retention metadata
            # could not be refreshed.
            pass
        return raw, transcript
    except (OSError, ValueError, TypeError, json.JSONDecodeError, PipelineError):
        return None


def _store_cached_transcript(
    root: Path,
    drive_file_id: str,
    video_sha256: str,
    raw: dict[str, Any],
) -> Path:
    path = _transcript_cache_path(root, drive_file_id)
    write_json(path, {
        "schema_version": TRANSCRIPT_CACHE_SCHEMA_VERSION,
        "drive_file_id": drive_file_id,
        "video_sha256": video_sha256,
        "transcript_id": str(raw.get("id") or ""),
        "cached_at_epoch": time.time(),
        "last_used_at_epoch": time.time(),
        "transcript": raw,
    })
    return path


def write_transcript_files(raw: dict[str, Any], transcript: Transcript, output_dir: Path) -> None:
    write_json(output_dir / "fireflies_transcript.json", raw)
    write_json(output_dir / "transcript.json", transcript.as_json())
    lines = [
        f"# {transcript.title}", "", "| Field | Value |", "|---|---|",
        f"| ID | `{transcript.transcript_id}` |", f"| Date | {transcript.date} |",
        f"| Duration | {transcript.duration} min |", f"| Fireflies URL | {transcript.url} |",
        "", "## Transcript", "",
    ]
    lines.extend(f"{row.timestamp} **{row.speaker}:** {row.text}" for row in transcript.utterances)
    (output_dir / "transcript.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_normalized_transcript(path: Path) -> Transcript:
    raw = read_json(path)
    rows = [Utterance(
        id=str(row["id"]), index=int(row["index"]), start=float(row["start"]),
        end=float(row["end"]), speaker=str(row["speaker"]), text=str(row["text"]),
        raw_text=str(row.get("raw_text") or ""),
    ) for row in raw["utterances"]]
    return Transcript(
        transcript_id=str(raw["transcript_id"]), title=str(raw.get("title") or ""),
        date=raw.get("date") or "", duration=float(raw.get("duration") or 0),
        url=str(raw.get("url") or ""), utterances=rows,
    )


def cleanup_controlled_copy(state: dict[str, Any]) -> dict[str, Any]:
    """Delete only the project-owned temporary Drive media after report creation."""
    controlled = state.get("controlled_drive_copy") or {}
    file_id = str(controlled.get("file_id") or "")
    if not file_id or state.get("controlled_copy_deleted"):
        return state
    delete_controlled_drive_copy(file_id)
    state["controlled_copy_deleted"] = True
    state["controlled_copy_deleted_at"] = time.time()
    return state


def ingest(
    google_drive_url: str,
    root: Path,
    *,
    transcript_timeout_seconds: int = 120 * 60,
) -> tuple[Transcript, Path, dict[str, Any]]:
    file_id = extract_drive_file_id(google_drive_url)
    work_dir = root / "work" / "ingest" / file_id
    state_path = work_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {
        "google_drive_url": google_drive_url, "drive_file_id": file_id
    }
    # A normalized transcript is the durable hand-off from Fireflies. Never
    # poll or submit Fireflies again when this artifact already exists.
    if state.get("output_dir"):
        cached_output = Path(state["output_dir"])
        transcript_path = cached_output / "transcript.json"
        output_video = cached_output / "source" / "video.mp4"
        if transcript_path.exists() and output_video.exists():
            return load_normalized_transcript(transcript_path), output_video, state
    work_video = work_dir / "source.mp4"
    work_dir.mkdir(parents=True, exist_ok=True)

    completed_video = None
    if state.get("output_dir"):
        candidate = Path(state["output_dir"]) / "source" / "video.mp4"
        if candidate.exists():
            completed_video = candidate

    active_video = completed_video or work_video

    if not state.get("video_sha256") or not active_video.exists():
        _, digest = download_drive(google_drive_url, work_video)
        state.update({"video_sha256": digest, "video_size": work_video.stat().st_size, "downloaded": True})
        write_json(state_path, state)
        active_video = work_video

    cached = _load_cached_transcript(root, file_id, str(state["video_sha256"]))
    if cached is not None:
        raw, transcript = cached
        output_dir = root / "outputs" / transcript.transcript_id
        source_dir = output_dir / "source"
        source_dir.mkdir(parents=True, exist_ok=True)
        output_video = source_dir / "video.mp4"
        if not output_video.exists():
            shutil.move(str(active_video), str(output_video))
        state.update({
            "transcript_id": transcript.transcript_id,
            "output_dir": str(output_dir),
            "status": "fireflies_cache_hit",
            "transcript_source": "fireflies_cache",
            "transcript_cache_path": str(_transcript_cache_path(root, file_id)),
        })
        write_json(state_path, state)
        write_transcript_files(raw, transcript, output_dir)
        log_event(
            root,
            "fireflies_transcript_cache_hit",
            drive_file_id=file_id,
            transcript_id=transcript.transcript_id,
        )
        return transcript, output_video, state

    title = str(state.get("fireflies_title") or f"stream-quality-{file_id}-{state['video_sha256'][:12]}")
    reference = str(state.get("client_reference_id") or f"sq-{file_id}-{state['video_sha256'][:12]}")
    state.update({"fireflies_title": title, "client_reference_id": reference})

    if not state.get("fireflies_submitted_at"):
        controlled = state.get("controlled_drive_copy")
        if not isinstance(controlled, dict) or not controlled.get("file_id") or not controlled.get("url"):
            controlled = upload_controlled_drive_copy(active_video, title)
            state["controlled_drive_copy"] = controlled
            write_json(state_path, state)
        else:
            # Migrate resumable jobs created before the direct-media endpoint
            # fix. The file ID stays the same, so no new Drive upload is needed.
            controlled["url"] = (
                "https://drive.usercontent.google.com/download"
                f"?id={controlled['file_id']}&export=download&confirm=t"
            )
            state["controlled_drive_copy"] = controlled
            write_json(state_path, state)
        if state.get("status") == "submitting":
            raise PipelineError("Fireflies submission status is uncertain; inspect the saved job before retrying to avoid duplicate transcription")
        verify_direct_media_url(str(controlled["url"]))
        state.update({"status": "submitting", "submission_started_at": time.time()})
        write_json(state_path, state)
        response = submit_upload_audio(controlled["url"], title, reference)
        state.update({"fireflies_submission": response, "fireflies_submitted_at": time.time(), "status": "locating_transcript"})
        write_json(state_path, state)

    raw = wait_for_transcript(
        title,
        float(state["fireflies_submitted_at"]),
        timeout_seconds=max(1, int(transcript_timeout_seconds)),
    )
    transcript = normalize_fireflies(raw)
    cache_path = _store_cached_transcript(root, file_id, str(state["video_sha256"]), raw)
    output_dir = root / "outputs" / transcript.transcript_id
    source_dir = output_dir / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    output_video = source_dir / "video.mp4"
    if not output_video.exists():
        shutil.move(str(active_video), str(output_video))
    state.update({
        "transcript_id": transcript.transcript_id,
        "output_dir": str(output_dir),
        "status": "fireflies_complete",
        "transcript_source": "fireflies_api",
        "transcript_cache_path": str(cache_path),
    })
    write_json(state_path, state)
    write_transcript_files(raw, transcript, output_dir)
    try:
        state = cleanup_controlled_copy(state)
        state.pop("controlled_copy_cleanup_error", None)
    except Exception as exc:
        # The transcript is already durable. Report generation can continue and
        # pipeline cleanup will retry this project-owned copy later.
        state["controlled_copy_cleanup_error"] = str(exc)[:1000]
    write_json(state_path, state)
    return transcript, output_video, state
