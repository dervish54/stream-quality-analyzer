"""Bounded, state-aware retention for Stream Quality runtime artifacts."""
from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import StreamQualityConfig
from .job_store import FileJobStore, STATES
from .operations import log_event


MEDIA_SUFFIXES = {
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi",
    ".jpg", ".jpeg", ".png", ".webp",
}


@dataclass(frozen=True)
class RetentionFile:
    category: str
    path: Path
    size: int
    mtime: float
    protected: bool


@dataclass(frozen=True)
class RetentionAction:
    category: str
    path: str
    size: int
    mtime: float
    reason: str


def _parse_time(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).timestamp()
    except ValueError:
        return None


def _read_job(path: Path) -> dict[str, Any] | None:
    for name in ("job.json", "job.corrupt.json"):
        candidate = path / name
        try:
            value = json.loads(candidate.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            return value
    return None


def _is_within(path: Path, roots: Iterable[Path]) -> bool:
    resolved = path.resolve()
    return any(resolved == root.resolve() or root.resolve() in resolved.parents for root in roots)


class RetentionManager:
    def __init__(
        self,
        runtime_root: Path,
        repository_root: Path,
        config: StreamQualityConfig,
        *,
        now: float | None = None,
        disk_usage: Callable[[str | os.PathLike[str]], Any] = shutil.disk_usage,
    ):
        self.runtime_root = runtime_root.resolve()
        self.repository_root = repository_root.resolve()
        self.config = config
        self.settings = config.data["retention"]
        self.now = time.time() if now is None else float(now)
        self.disk_usage = disk_usage
        self.store = FileJobStore(self.runtime_root)

    def _job_artifact_roots(self, job: dict[str, Any]) -> list[Path]:
        job_id = str(job.get("job_id") or "")
        drive = job.get("drive") if isinstance(job.get("drive"), dict) else {}
        file_id = str(drive.get("drive_file_id") or "")
        roots: list[Path] = []
        if file_id:
            ingest = self.runtime_root / "work" / "ingest" / file_id
            roots.append(ingest)
            state_path = ingest / "state.json"
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                output = str(state.get("output_dir") or "") if isinstance(state, dict) else ""
                if output:
                    roots.append(Path(output))
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                pass
        if job_id:
            roots.extend([
                self.runtime_root / "work" / "duration_probe" / job_id,
                self.runtime_root / "delivery_bundles" / job_id,
            ])
        output = str(job.get("output_dir") or "").strip()
        if output:
            roots.append(Path(output))
        bundle = str(job.get("delivery_bundle") or "").strip()
        if bundle:
            roots.append(Path(bundle))
        return [path.resolve() for path in roots if _is_within(path, [self.runtime_root])]

    def _protected_roots(self) -> list[Path]:
        running: list[tuple[dict[str, Any], list[Path]]] = []
        queued: list[tuple[dict[str, Any], list[Path]]] = []
        protected: list[Path] = []
        bundle_ttl = self.settings["rules"]["delivery_bundles"]["max_age_hours"] * 3600
        for state in STATES:
            state_root = self.runtime_root / "jobs" / state
            for path in state_root.iterdir() if state_root.exists() else ():
                if not path.is_dir() or path.name.startswith("."):
                    continue
                job = _read_job(path)
                if job is None:
                    continue
                roots = self._job_artifact_roots(job)
                if state == "running":
                    running.append((job, roots))
                    protected.extend(roots)
                elif state == "queued":
                    queued.append((job, roots))
                    if str(job.get("stage") or "").startswith("delivery"):
                        protected.extend(roots)
                elif state == "attention_required":
                    updated = _parse_time(job.get("updated_at_utc") or job.get("quarantined_at_utc"))
                    if updated is not None and self.now - updated < bundle_ttl:
                        protected.extend(root for root in roots if root.parent.name == "delivery_bundles")

        # Preserve at most one resumable queued media set, and only while no
        # running job already owns local media. Other queued jobs remain fully
        # reproducible from Drive and their small state files are retained.
        if not running:
            horizon = self.settings["queued_media_hours"] * 3600
            resumable: list[tuple[float, dict[str, Any], list[Path]]] = []
            for job, roots in queued:
                updated = _parse_time(job.get("retry_scheduled_at_utc") or job.get("updated_at_utc"))
                if updated is None or self.now - updated > horizon:
                    continue
                resumable.append((float(job.get("next_attempt_at_epoch") or 0), job, roots))
            if resumable:
                _retry_at, _job, roots = min(resumable, key=lambda item: item[0])
                protected.extend(roots)
        return list(dict.fromkeys(protected))

    def _specifications(self):
        runtime = self.runtime_root
        repository = self.repository_root
        temporary = lambda path: (
            path.name != ".jobs.lock"
            and (path.name.startswith(".") or path.suffix.lower() == ".tmp")
        )
        media = lambda path: path.suffix.lower() in MEDIA_SUFFIXES
        return [
            ("temporary_files", [runtime], temporary),
            ("work_media", [runtime / "work"], media),
            ("output_media", [runtime / "outputs"], media),
            ("output_artifacts", [runtime / "outputs"], lambda path: not media(path)),
            ("fireflies_cache", [runtime / "cache" / "fireflies_transcripts"], lambda _path: True),
            ("delivery_bundles", [runtime / "delivery_bundles"], lambda _path: True),
            ("logs", [runtime / "logs"], lambda _path: True),
            ("report_replays", [runtime / "report_replays"], lambda _path: True),
            ("backups", [
                runtime / "manual-rerun-backups", runtime / "manual-requeue-backups",
                runtime / "manual-stop-backups", runtime / "deploy-backups",
                runtime / "diagnostics",
            ], lambda _path: True),
            ("legacy_exports", [repository / "exports"], lambda _path: True),
            ("live_meet_audit", [repository / "runtime" / "live_meet" / "audit"], lambda _path: True),
        ]

    def _inventory(self) -> tuple[list[RetentionFile], list[Path]]:
        protected_roots = self._protected_roots()
        newest_logs: set[Path] = set()
        logs_root = self.runtime_root / "logs"
        if logs_root.exists():
            by_parent: dict[Path, list[Path]] = {}
            for candidate in logs_root.rglob("*"):
                if candidate.is_file():
                    by_parent.setdefault(candidate.parent, []).append(candidate)
            for candidates in by_parent.values():
                try:
                    newest_logs.add(max(candidates, key=lambda path: path.stat().st_mtime))
                except OSError:
                    continue
        assigned: set[Path] = set()
        files: list[RetentionFile] = []
        managed_roots: list[Path] = []
        for category, roots, matcher in self._specifications():
            for root in roots:
                root = root.resolve()
                managed_roots.append(root)
                if not root.exists():
                    continue
                for path in root.rglob("*"):
                    if not path.is_file() or path in assigned or not matcher(path):
                        continue
                    assigned.add(path)
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    files.append(RetentionFile(
                        category=category,
                        path=path,
                        size=stat.st_size,
                        mtime=stat.st_mtime,
                        protected=(
                            path in newest_logs
                            or any(
                                path.resolve() == candidate or candidate in path.resolve().parents
                                for candidate in protected_roots
                            )
                        ),
                    ))
        return files, list(dict.fromkeys(managed_roots))

    def plan(self) -> dict[str, Any]:
        if not self.settings["enabled"]:
            usage = self.disk_usage(self.repository_root)
            return {"enabled": False, "free_bytes": int(usage.free), "actions": []}
        files, _roots = self._inventory()
        grace = self.settings["minimum_delete_age_minutes"] * 60
        selected: dict[Path, RetentionAction] = {}
        totals: dict[str, int] = {}
        for category, _category_roots, _matcher in self._specifications():
            rule = self.settings["rules"][category]
            category_files = [item for item in files if item.category == category]
            total = sum(item.size for item in category_files)
            totals[category] = total
            ttl = rule["max_age_hours"] * 3600
            candidates = [
                item for item in category_files
                if not item.protected and self.now - item.mtime >= grace
            ]
            for item in sorted(candidates, key=lambda value: value.mtime):
                if self.now - item.mtime >= ttl:
                    selected[item.path] = RetentionAction(
                        category, str(item.path), item.size, item.mtime, "expired",
                    )
            projected = total - sum(
                action.size for action in selected.values() if action.category == category
            )
            maximum = int(rule["max_mb"] * 1024 * 1024)
            if projected > maximum:
                for item in sorted(candidates, key=lambda value: value.mtime):
                    if item.path in selected:
                        continue
                    selected[item.path] = RetentionAction(
                        category, str(item.path), item.size, item.mtime, "category_limit",
                    )
                    projected -= item.size
                    if projected <= maximum:
                        break

        usage = self.disk_usage(self.repository_root)
        projected_free = int(usage.free) + sum(action.size for action in selected.values())
        minimum_free = int(self.settings["minimum_free_mb"] * 1024 * 1024)
        target_free = int(self.settings["target_free_mb"] * 1024 * 1024)
        if int(usage.free) < minimum_free and projected_free < target_free:
            pressure_candidates = sorted(
                (
                    item for item in files
                    if not item.protected
                    and item.path not in selected
                    and self.now - item.mtime >= grace
                ),
                key=lambda item: (item.mtime, -item.size),
            )
            for item in pressure_candidates:
                selected[item.path] = RetentionAction(
                    item.category, str(item.path), item.size, item.mtime, "disk_pressure",
                )
                projected_free += item.size
                if projected_free >= target_free:
                    break
        actions = sorted(selected.values(), key=lambda item: (item.category, item.mtime, item.path))
        return {
            "enabled": True,
            "generated_at_epoch": self.now,
            "free_bytes": int(usage.free),
            "projected_free_bytes": projected_free,
            "category_bytes": totals,
            "protected_files": sum(1 for item in files if item.protected),
            "actions": [asdict(action) for action in actions],
        }

    def apply(self) -> dict[str, Any]:
        with self.store.exclusive():
            plan = self.plan()
            deleted: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            _files, managed_roots = self._inventory()
            for action in plan["actions"]:
                path = Path(action["path"])
                if not _is_within(path, managed_roots):
                    skipped.append(action | {"skip_reason": "outside_managed_roots"})
                    continue
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    deleted.append(action | {"already_absent": True})
                    continue
                except OSError as exc:
                    skipped.append(action | {"skip_reason": f"stat_failed: {exc}"})
                    continue
                if stat.st_size != action["size"] or stat.st_mtime != action["mtime"]:
                    skipped.append(action | {"skip_reason": "changed_since_plan"})
                    continue
                try:
                    path.unlink()
                except OSError as exc:
                    skipped.append(action | {"skip_reason": f"delete_failed: {exc}"})
                    continue
                deleted.append(action)
            self._remove_empty_directories(managed_roots)
            result = {key: value for key, value in plan.items() if key != "actions"} | {
                "planned_files": len(plan["actions"]),
                "planned_bytes": sum(item["size"] for item in plan["actions"]),
                "deleted_files": len(deleted),
                "deleted_bytes": sum(item["size"] for item in deleted),
                "skipped_files": len(skipped),
                "skipped": skipped[:20],
            }
            log_event(
                self.runtime_root,
                "stream_quality_retention_complete",
                deleted_files=result["deleted_files"],
                deleted_bytes=result["deleted_bytes"],
                planned_files=result["planned_files"],
                skipped_files=result["skipped_files"],
            )
            return result

    def _remove_empty_directories(self, roots: Iterable[Path]) -> None:
        jobs_root = (self.runtime_root / "jobs").resolve()
        protected_roots = self._protected_roots()
        for root in roots:
            if not root.exists():
                continue
            directories = sorted(
                (path for path in root.rglob("*") if path.is_dir()),
                key=lambda path: len(path.parts),
                reverse=True,
            )
            for path in directories:
                resolved = path.resolve()
                if resolved == jobs_root or jobs_root in resolved.parents:
                    continue
                # A running pipeline can have an intentionally empty call
                # directory while AGY is still executing. Retention must not
                # remove it between call_dir.mkdir() and stdout persistence.
                if any(
                    resolved == protected or protected in resolved.parents
                    for protected in protected_roots
                ):
                    continue
                try:
                    path.rmdir()
                except OSError:
                    pass
