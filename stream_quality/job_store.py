"""Maildir-style durable jobs for the stream-quality worker."""
from __future__ import annotations

import json
import os
import shutil
import time
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STATES = (
    "queued",
    "running",
    "completed",
    "completed_partial",
    "skipped",
    "failed",
    "attention_required",
)
TERMINAL_STATES = {"completed", "completed_partial", "skipped", "failed", "attention_required"}
_LOCK = threading.RLock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


class FileJobStore:
    def __init__(self, root: Path):
        self.root = root
        self.jobs_root = root / "jobs"
        self._ensure_state_directories()

    def _ensure_state_directories(self) -> None:
        for state in STATES:
            (self.jobs_root / state).mkdir(parents=True, exist_ok=True)

    def _state_path(self, state: str, job_id: str) -> Path:
        if state not in STATES:
            raise ValueError(f"unknown job state: {state}")
        return self.jobs_root / state / job_id

    @contextmanager
    def exclusive(self):
        """Serialize worker claims with retention planning and deletion."""
        lock_path = self.root / ".jobs.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, lock_path.open("a+") as stream:
            try:
                import fcntl  # type: ignore[import-not-found]
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            except ImportError:
                fcntl = None  # type: ignore[assignment]
            try:
                yield
            finally:
                if "fcntl" in locals() and fcntl is not None:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def find(self, job_id: str) -> tuple[str, Path] | None:
        for state in STATES:
            path = self._state_path(state, job_id)
            if path.is_dir():
                return state, path
        return None

    def read_path(self, path: Path) -> dict[str, Any]:
        value = json.loads((path / "job.json").read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError(f"job is not an object: {path}")
        return value

    def quarantine(self, path: Path, *, reason: str) -> Path | None:
        """Keep a malformed job durable without letting it crash the worker."""
        if not path.is_dir():
            return None
        job_id = path.name
        target = self._state_path("attention_required", job_id)
        if target.exists():
            target = self._state_path(
                "attention_required", f"{job_id}-corrupt-{uuid.uuid4().hex[:8]}"
            )
        os.replace(path, target)
        broken = target / "job.json"
        if broken.exists():
            broken.replace(target / "job.corrupt.json")
        atomic_write_json(target / "job.json", {
            "schema_version": 1,
            "job_id": job_id,
            "state": "attention_required",
            "stage": "corrupt_job",
            "terminal_reason": "corrupt_job_file",
            "last_error": reason[:2000],
            "quarantined_at_utc": utc_now(),
        })
        return target

    def read(self, job_id: str) -> tuple[str, dict[str, Any]] | None:
        located = self.find(job_id)
        if located is None:
            return None
        state, path = located
        return state, self.read_path(path)

    def create(self, job: dict[str, Any]) -> bool:
        job_id = str(job["job_id"])
        if self.find(job_id) is not None:
            return False
        temporary = self.jobs_root / f".new-{job_id}-{uuid.uuid4().hex}"
        temporary.mkdir(parents=True)
        try:
            atomic_write_json(temporary / "job.json", job)
            try:
                os.replace(temporary, self._state_path("queued", job_id))
            except FileExistsError:
                return False
            return True
        finally:
            if temporary.exists():
                shutil.rmtree(temporary, ignore_errors=True)

    def update_path(self, path: Path, job: dict[str, Any]) -> dict[str, Any]:
        job["updated_at_utc"] = utc_now()
        atomic_write_json(path / "job.json", job)
        return job

    def update(self, job_id: str, **fields: Any) -> dict[str, Any]:
        located = self.find(job_id)
        if located is None:
            raise KeyError(job_id)
        _state, path = located
        job = self.read_path(path)
        job.update(fields)
        return self.update_path(path, job)

    def move(self, job_id: str, expected_state: str, target_state: str, **fields: Any) -> dict[str, Any] | None:
        source = self._state_path(expected_state, job_id)
        target = self._state_path(target_state, job_id)
        if not source.is_dir() or target.exists():
            return None
        os.replace(source, target)
        job = self.read_path(target)
        job.update(fields)
        job["state"] = target_state
        return self.update_path(target, job)

    @staticmethod
    def _claim_order(job: dict[str, Any]) -> tuple[str, str, str]:
        drive = job.get("drive") if isinstance(job.get("drive"), dict) else {}
        queued_at = str(job.get("created_at_utc") or "")
        drive_created = str(drive.get("created_time") or queued_at)
        return drive_created, queued_at, str(job.get("job_id") or "")

    def claim(self) -> dict[str, Any] | None:
        with self.exclusive():
            return self._claim_unlocked()

    def _claim_unlocked(self) -> dict[str, Any] | None:
        self._ensure_state_directories()
        candidates: list[tuple[tuple[str, str, str], Path, dict[str, Any]]] = []
        now = time.time()
        for path in self._state_path("queued", "_").parent.iterdir():
            if not path.is_dir() or path.name.startswith("."):
                continue
            try:
                job = self.read_path(path)
                if float(job.get("next_attempt_at_epoch") or 0) <= now:
                    candidates.append((self._claim_order(job), path, job))
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                self.quarantine(path, reason=f"Cannot read queued job: {exc}")
                continue
        for _order, path, _job in sorted(candidates, key=lambda item: item[0]):
            claimed = self.move(
                path.name,
                "queued",
                "running",
                claimed_at_utc=utc_now(),
            )
            if claimed is not None:
                return claimed
        return None

    def recover_running(self) -> list[str]:
        recovered: list[str] = []
        for path in self._state_path("running", "_").parent.iterdir():
            if not path.is_dir() or path.name.startswith("."):
                continue
            try:
                self.read_path(path)
                job = self.move(
                    path.name,
                    "running",
                    "queued",
                    recovered_after_restart_at_utc=utc_now(),
                    next_attempt_at_epoch=0,
                )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                # Validate before moving so quarantine still has the original
                # running path when JSON is malformed.
                located = self.find(path.name)
                if located is not None:
                    self.quarantine(located[1], reason=f"Cannot recover running job: {exc}")
                continue
            if job is not None:
                recovered.append(path.name)
        return recovered

    def counts(self) -> dict[str, int]:
        return {
            state: sum(1 for path in self._state_path(state, "_").parent.iterdir() if path.is_dir() and not path.name.startswith("."))
            for state in STATES
        }
