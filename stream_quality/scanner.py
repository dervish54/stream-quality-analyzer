"""One-shot Google Drive scanner used by a systemd timer."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import StreamQualityConfig
from .core import PipelineError, read_json
from .ingest import get_drive_service
from .job_store import FileJobStore, atomic_write_json, utc_now
from .operations import log_event


def _parse_drive_time(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _list_files(config: StreamQualityConfig) -> list[dict[str, Any]]:
    service = get_drive_service()
    discovered: dict[str, dict[str, Any]] = {}
    for configured in config.folders:
        folder_id = configured["id"]
        metadata = service.files().get(
            fileId=folder_id,
            fields="id,name,mimeType",
            supportsAllDrives=True,
        ).execute()
        if metadata.get("mimeType") != "application/vnd.google-apps.folder":
            raise PipelineError(f"Configured Drive ID is not a folder: {folder_id}")
        token = None
        while True:
            page = service.files().list(
                q=f"'{folder_id}' in parents and trashed=false",
                fields=(
                    "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,"
                    "webViewLink,videoMediaMetadata(durationMillis))"
                ),
                pageSize=1000,
                pageToken=token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()
            for item in page.get("files") or []:
                if not str(item.get("mimeType") or "").startswith("video/"):
                    continue
                file_id = str(item["id"])
                if file_id in discovered:
                    continue
                duration = ((item.get("videoMediaMetadata") or {}).get("durationMillis"))
                discovered[file_id] = {
                    "drive_file_id": file_id,
                    "file_name": str(item.get("name") or file_id),
                    "folder_id": folder_id,
                    "folder_name": str(metadata.get("name") or configured["name"]),
                    "drive_file_url": str(item.get("webViewLink") or f"https://drive.google.com/file/d/{file_id}/view"),
                    "created_time": str(item.get("createdTime") or ""),
                    "modified_time": str(item.get("modifiedTime") or ""),
                    "size": int(item.get("size") or 0),
                    "duration_millis": int(duration) if duration is not None else None,
                }
            token = page.get("nextPageToken")
            if not token:
                break
    return list(discovered.values())


def _state_path(runtime_root: Path) -> Path:
    return runtime_root / "scanner_state.json"


def initialize_snapshot(runtime_root: Path, config: StreamQualityConfig, *, replace: bool = False) -> dict[str, Any]:
    state_path = _state_path(runtime_root)
    if state_path.exists() and not replace:
        raise PipelineError("stream-quality snapshot already exists; refusing to replace it")
    files = _list_files(config)  # Do not write a baseline until every folder succeeded.
    now_epoch = time.time()
    state = {
        "schema_version": 1,
        "snapshot_at_utc": datetime.fromtimestamp(now_epoch, timezone.utc).isoformat(),
        "snapshot_at_epoch": now_epoch,
        "baseline_file_ids": sorted(item["drive_file_id"] for item in files),
        "observations": {},
        "last_successful_scan_at_utc": utc_now(),
    }
    atomic_write_json(state_path, state)
    log_event(runtime_root, "stream_quality_snapshot_created", files=len(files))
    return state


def validate_sources(config: StreamQualityConfig) -> dict[str, int]:
    """Read every configured folder without modifying scanner state."""
    files = _list_files(config)
    return {"folders": len(config.folders), "video_files": len(files)}


def _new_job(item: dict[str, Any], config: StreamQualityConfig) -> dict[str, Any]:
    now_epoch = time.time()
    job_id = f"drive-{item['drive_file_id']}"
    return {
        "schema_version": 1,
        "job_id": job_id,
        "state": "queued",
        "stage": "duration_probe",
        "created_at_utc": utc_now(),
        "created_at_epoch": now_epoch,
        "updated_at_utc": utc_now(),
        "next_attempt_at_epoch": 0,
        # Queue time must not consume the processing budget: a single worker
        # can legitimately leave later jobs waiting behind a long report.
        "processing_started_at_epoch": None,
        "global_deadline_at_epoch": None,
        "drive": item,
        "config_snapshot": config.snapshot(),
        "stage_attempts": {},
        "delivery": {"message_ids": [], "document_message_id": None, "state": "not_started"},
        "output_dir": None,
        "last_error": None,
        "partial": False,
    }


def backfill_since(
    runtime_root: Path,
    config: StreamQualityConfig,
    *,
    since_epoch: float,
    apply: bool = False,
) -> dict[str, Any]:
    """Preview or explicitly enqueue files created after ``since_epoch``.

    This is deliberately separate from the regular scanner: its purpose is a
    controlled, one-off recovery window and it must not weaken the baseline
    rule used by normal periodic scans. Existing jobs remain the durable
    deduplication record.
    """
    store = FileJobStore(runtime_root)
    candidates: list[dict[str, Any]] = []
    skipped_existing = 0
    skipped_invalid_time = 0

    for item in _list_files(config):
        try:
            created_epoch = _parse_drive_time(item["created_time"])
        except (TypeError, ValueError):
            skipped_invalid_time += 1
            continue
        if created_epoch <= since_epoch:
            continue
        job_id = f"drive-{item['drive_file_id']}"
        if store.find(job_id) is not None:
            skipped_existing += 1
            continue
        candidates.append(item)

    candidates.sort(key=lambda item: (item["created_time"], item["drive_file_id"]))
    enqueued: list[str] = []
    if apply:
        for item in candidates:
            job = _new_job(item, config)
            job["backfill"] = {
                "requested_at_utc": utc_now(),
                "since_epoch": since_epoch,
            }
            if store.create(job):
                enqueued.append(job["job_id"])
                log_event(
                    runtime_root,
                    "stream_quality_backfill_job_enqueued",
                    job_id=job["job_id"],
                    file_id=item["drive_file_id"],
                )

    return {
        "mode": "backfill",
        "applied": apply,
        "since_epoch": since_epoch,
        "candidate_count": len(candidates),
        "skipped_existing_jobs": skipped_existing,
        "skipped_invalid_created_time": skipped_invalid_time,
        "candidates": [
            {
                "job_id": f"drive-{item['drive_file_id']}",
                "drive_file_id": item["drive_file_id"],
                "file_name": item["file_name"],
                "folder_name": item["folder_name"],
                "created_time": item["created_time"],
                "duration_millis": item["duration_millis"],
            }
            for item in candidates
        ],
        "enqueued_job_ids": enqueued,
    }


def scan_once(runtime_root: Path, config: StreamQualityConfig) -> dict[str, int]:
    state_path = _state_path(runtime_root)
    if not state_path.exists():
        state = initialize_snapshot(runtime_root, config)
        return {"mode": "snapshot", "files": len(state["baseline_file_ids"]), "created_jobs": 0}

    state = read_json(state_path)
    if not isinstance(state, dict) or not isinstance(state.get("snapshot_at_epoch"), (int, float)):
        raise PipelineError("stream-quality scanner state is invalid")
    files = _list_files(config)  # Full listing succeeds before any state mutation.
    snapshot_epoch = float(state["snapshot_at_epoch"])
    baseline_ids = set(str(item) for item in state.get("baseline_file_ids") or [])
    observations = state.get("observations") if isinstance(state.get("observations"), dict) else {}
    store = FileJobStore(runtime_root)
    created = 0
    current_ids: set[str] = set()

    for item in files:
        file_id = item["drive_file_id"]
        current_ids.add(file_id)
        try:
            created_epoch = _parse_drive_time(item["created_time"])
        except (TypeError, ValueError):
            log_event(runtime_root, "stream_quality_file_skipped_invalid_created_time", file_id=file_id)
            continue
        if created_epoch <= snapshot_epoch or file_id in baseline_ids:
            continue
        # A queued or terminal job is the durable deduplication record. Check
        # it before recreating a stability observation on later scans.
        if store.find(f"drive-{file_id}") is not None:
            observations.pop(file_id, None)
            continue
        previous = observations.get(file_id) if isinstance(observations.get(file_id), dict) else {}
        stable_count = int(previous.get("stable_count") or 0) + 1 if previous.get("size") == item["size"] else 1
        observations[file_id] = {
            "size": item["size"],
            "stable_count": stable_count,
            "last_seen_at_utc": utc_now(),
        }
        if stable_count < config.data["stability_observations"]:
            continue
        if store.create(_new_job(item, config)):
            created += 1
            observations.pop(file_id, None)
            log_event(runtime_root, "stream_quality_job_enqueued", job_id=f"drive-{file_id}", file_id=file_id)

    for file_id in list(observations):
        if file_id not in current_ids:
            observations.pop(file_id, None)
    state["observations"] = observations
    state["last_successful_scan_at_utc"] = utc_now()
    atomic_write_json(state_path, state)
    log_event(runtime_root, "stream_quality_scan_complete", files=len(files), created_jobs=created)
    return {"mode": "scan", "files": len(files), "created_jobs": created}
