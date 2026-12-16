"""Sequential, resumable worker for Google Drive stream-quality jobs."""
from __future__ import annotations

import html
import hashlib
import json
import multiprocessing
import os
import random
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import StreamQualityConfig, StreamQualityConfigError, load_config, streamer_name, validate_config
from .agy_accounts import AGYAuthError, AGYQuotaExceeded, configure_agy_accounts, drain_quota_events, next_available_at_epoch
from .core import PipelineError, read_json, write_json
from .ingest import cleanup_controlled_copy, download_drive
from .job_store import FileJobStore, utc_now
from .operations import log_event
from .pipeline import run as run_pipeline
from .telegram import (
    TelegramDeliveryUncertain,
    report_chunks,
    send_document,
    send_message,
    send_rich_message,
    verify_destination,
)


class JobDeadlineExceeded(PipelineError):
    pass


def _global_timeout_message(job: dict[str, Any], suffix: str = "") -> str:
    snapshot = job.get("config_snapshot") or {}
    seconds = int(snapshot.get("global_timeout_seconds") or 75 * 60)
    minutes = seconds / 60
    label = str(int(minutes)) if minutes.is_integer() else f"{minutes:g}"
    return f"Global job timeout exceeded after {label} minutes{suffix}"


def _log_deadline_stage_failure(
    runtime_root: Path,
    job: dict[str, Any],
    error: str,
) -> None:
    started_epoch = job.get("last_stage_started_at_epoch")
    elapsed = (
        max(0.0, time.time() - float(started_epoch))
        if isinstance(started_epoch, (int, float))
        else 0.0
    )
    log_event(
        runtime_root,
        "pipeline_stage_failed",
        stage=str(job.get("stage") or "pipeline"),
        job_id=str(job.get("job_id") or ""),
        started_at_utc=str(job.get("last_stage_started_at_utc") or ""),
        elapsed_seconds=round(elapsed, 3),
        error=error,
        failure_source="worker_deadline",
    )


def _safe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:2000]


def _coach_delivery_chunks(coach: dict[str, Any] | None) -> list[tuple[str, int, str]]:
    if not coach:
        return []
    variants = coach.get("variants")
    if isinstance(variants, dict):
        languages = (["ru"] if "ru" in variants else []) + [key for key in variants if key != "ru"]
        return [
            (language, index, str(chunk))
            for language in languages
            for index, chunk in enumerate((variants.get(language) or {}).get("chunks") or [])
        ]
    return [("ru", index, str(chunk)) for index, chunk in enumerate(coach.get("chunks") or [])]


def _job_config(job: dict[str, Any]) -> StreamQualityConfig:
    return StreamQualityConfig(
        path=Path("<job snapshot>"),
        data=validate_config(job["config_snapshot"]),
    )


def _duration_seconds(runtime_root: Path, job: dict[str, Any]) -> float:
    drive = job["drive"]
    value = drive.get("duration_millis")
    if isinstance(value, (int, float)) and value > 0:
        return float(value) / 1000

    probe_path = runtime_root / "work" / "duration_probe" / job["job_id"] / "source.mp4"
    download_drive(str(drive["drive_file_url"]), probe_path)
    try:
        completed = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(probe_path)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if completed.returncode:
            raise PipelineError(f"ffprobe failed: {completed.stderr[-500:]}")
        duration = float(completed.stdout.strip())
        if duration <= 0:
            raise PipelineError("ffprobe returned a non-positive duration")
        return duration
    finally:
        if probe_path.parent.exists():
            shutil.rmtree(probe_path.parent, ignore_errors=True)


def _existing_output_dir(runtime_root: Path, job: dict[str, Any]) -> Path | None:
    configured = str(job.get("output_dir") or "").strip()
    if configured:
        path = Path(configured)
        if path.is_dir():
            return path
    state_path = runtime_root / "work" / "ingest" / str(job["drive"]["drive_file_id"]) / "state.json"
    if not state_path.exists():
        return None
    try:
        output = str(read_json(state_path).get("output_dir") or "").strip()
    except (OSError, json.JSONDecodeError):
        return None
    if not output:
        return None
    path = Path(output)
    return path if path.is_dir() else None


def _partial_notice(job: dict[str, Any], error: str) -> str:
    drive = job["drive"]
    return (
        "<b>Stream Quality: неполный отчёт недоступен</b>\n"
        f"Файл: <code>{html.escape(str(drive.get('file_name') or drive.get('drive_file_id')))}</code>\n"
        f"Этап: <code>{html.escape(str(job.get('failure_stage') or job.get('stage') or 'unknown'))}</code>\n"
        f"Job ID: <code>{html.escape(str(job['job_id']))}</code>\n"
        f"Причина: <code>{html.escape(error[:900])}</code>"
    )


def _diagnostic_fingerprint(job: dict[str, Any], error: str, action: str) -> str:
    material = "\n".join((
        str(job.get("job_id") or ""), str(job.get("stage") or ""),
        str(job.get("failure_stage") or ""), action, error[:1_000],
        str((job.get("stage_attempts") or {}).get(str(job.get("stage") or ""), 0)),
        str(job.get("quota_events") or 0),
    ))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _diagnostic_notice(job: dict[str, Any], error: str, action: str) -> str:
    drive = job["drive"]
    return (
        "<b>Stream Quality: ошибка обработки</b>\n"
        f"Стример: {html.escape(streamer_name(drive))}\n"
        f"Файл: <code>{html.escape(str(drive.get('file_name') or drive.get('drive_file_id')))}</code>\n"
        f"Этап: <code>{html.escape(str(job.get('failure_stage') or job.get('stage') or 'unknown'))}</code>\n"
        f"Job ID: <code>{html.escape(str(job['job_id']))}</code>\n"
        f"Причина: <code>{html.escape(error[:900])}</code>\n"
        f"Действие: {html.escape(action)}"
    )


def _pipeline_child(
    runtime_root_text: str,
    job_id: str,
    drive_url: str,
    source_context: dict[str, Any],
    deadline_epoch: float,
    editors: list[str],
    agy_accounts_config: dict[str, Any],
    coach_report_enabled: bool,
    result_connection: Any,
) -> None:
    """Run a job in a process group that can be terminated at the deadline."""
    if os.name == "posix":
        try:
            os.setsid()
        except OSError:
            pass
    runtime_root = Path(runtime_root_text)
    store = FileJobStore(runtime_root)

    def mark_stage(stage: str) -> None:
        store.update(
            job_id,
            stage=stage,
            last_stage_started_at_utc=utc_now(),
            last_stage_started_at_epoch=time.time(),
        )

    try:
        pipeline_source = dict(source_context)
        pipeline_source.setdefault("job_id", job_id)
        report = run_pipeline(
            drive_url,
            runtime_root,
            source_context=pipeline_source,
            deadline_epoch=deadline_epoch,
            google_sheet_editors=editors,
            stage_callback=mark_stage,
            agy_accounts_config=agy_accounts_config,
            coach_report_enabled=coach_report_enabled,
        )
        result_connection.send({"status": "ok", "report_path": str(report), "quota_events": drain_quota_events()})
    except AGYQuotaExceeded as exc:
        try:
            result_connection.send({
                "status": "failed", "error_kind": "agy_quota", "error": _safe_error(exc),
                "account_id": exc.account_id, "retry_at_epoch": exc.retry_at_epoch,
                "reset_seconds": exc.parsed_reset_seconds, "quota_events": drain_quota_events(),
            })
        except (BrokenPipeError, EOFError, OSError):
            pass
    except AGYAuthError as exc:
        try:
            result_connection.send({
                "status": "failed", "error_kind": "agy_auth", "error": _safe_error(exc),
                "account_id": exc.account_id,
            })
        except (BrokenPipeError, EOFError, OSError):
            pass
    except BaseException as exc:
        try:
            result = {"status": "failed", "error": _safe_error(exc)}
            failure_stage = getattr(exc, "failure_stage", None)
            if isinstance(failure_stage, str) and failure_stage:
                result["failure_stage"] = failure_stage
            result_connection.send(result)
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        result_connection.close()


def _duration_probe_child(
    runtime_root_text: str,
    job: dict[str, Any],
    result_connection: Any,
) -> None:
    if os.name == "posix":
        try:
            os.setsid()
        except OSError:
            pass
    try:
        result_connection.send({
            "status": "ok",
            "duration_seconds": _duration_seconds(Path(runtime_root_text), job),
        })
    except BaseException as exc:
        try:
            result_connection.send({"status": "failed", "error": _safe_error(exc)})
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        result_connection.close()


class StreamQualityWorker:
    def __init__(self, runtime_root: Path, config_path: Path):
        self.runtime_root = runtime_root
        self.config_path = config_path
        self.store = FileJobStore(runtime_root)
        self._last_good_config: StreamQualityConfig | None = None
        self._last_config_error = ""

    def _load_current_config(self) -> StreamQualityConfig:
        try:
            config = load_config(self.config_path)
        except (StreamQualityConfigError, OSError) as exc:
            error = _safe_error(exc)
            if self._last_good_config is None:
                raise PipelineError(error) from exc
            if error != self._last_config_error:
                log_event(self.runtime_root, "stream_quality_config_reload_rejected", error=error)
                self._last_config_error = error
            return self._last_good_config
        self._last_good_config = config
        self._last_config_error = ""
        return config

    def _refresh_running(self, job: dict[str, Any]) -> dict[str, Any]:
        located = self.store.read(str(job["job_id"]))
        if located is None:
            raise PipelineError(f"job disappeared: {job['job_id']}")
        state, current = located
        if state != "running":
            raise PipelineError(f"job {job['job_id']} is no longer running ({state})")
        return current

    def _refresh_final_retry_timeout(self, job: dict[str, Any]) -> dict[str, Any]:
        if int(job.get("final_retry_count") or 0) < 1:
            return job
        if job.get("processing_started_at_epoch") is not None:
            return job
        current = self._load_current_config()
        snapshot = dict(job.get("config_snapshot") or {})
        current_timeout = int(current.data["global_timeout_seconds"])
        if int(snapshot.get("global_timeout_seconds") or 0) == current_timeout:
            return job
        snapshot["global_timeout_seconds"] = current_timeout
        job["config_snapshot"] = snapshot
        self._persist_running(job)
        log_event(
            self.runtime_root,
            "stream_quality_final_retry_timeout_migrated",
            job_id=job["job_id"],
            global_timeout_seconds=current_timeout,
        )
        return job

    def _config_for_job(self, job: dict[str, Any]) -> StreamQualityConfig:
        """Load a job snapshot, upgrading pre-delivery-schema jobs once."""
        try:
            return _job_config(job)
        except (KeyError, StreamQualityConfigError):
            snapshot = job.get("config_snapshot")
            if not isinstance(snapshot, dict) or int(snapshot.get("schema_version") or 1) >= 2:
                raise
            config = self._load_current_config()
            job["config_snapshot"] = config.snapshot()
            self._persist_running(job)
            log_event(
                self.runtime_root,
                "stream_quality_job_config_migrated",
                job_id=job["job_id"],
                from_schema=int(snapshot.get("schema_version") or 1),
                to_schema=config.data["schema_version"],
            )
            return config

    def _persist_running(self, job: dict[str, Any]) -> dict[str, Any]:
        return self.store.update_path(self.store._state_path("running", job["job_id"]), job)

    def _set_stage(self, job: dict[str, Any], stage: str, **fields: Any) -> dict[str, Any]:
        job["stage"] = stage
        job.update(fields)
        return self._persist_running(job)

    def recover(self) -> None:
        for job_id in self.store.recover_running():
            log_event(self.runtime_root, "stream_quality_job_recovered", job_id=job_id)

    def _move_attention(self, job: dict[str, Any], reason: str, error: str, **fields: Any) -> None:
        self.store.move(
            job["job_id"],
            "running",
            "attention_required",
            terminal_reason=reason,
            last_error=error,
            **fields,
        )
        log_event(self.runtime_root, "stream_quality_attention_required", job_id=job["job_id"], reason=reason, error=error)

    def _notify_diagnostic(self, job: dict[str, Any], error: str, action: str) -> None:
        """Best-effort private error delivery; it never redirects an error to growth."""
        config = self._config_for_job(job)
        fingerprint = _diagnostic_fingerprint(job, error, action)
        diagnostic = dict(job.get("diagnostic_delivery") or {})
        events = dict(diagnostic.get("events") or {})
        existing = events.get(fingerprint)
        if isinstance(existing, dict) and existing.get("state") == "confirmed":
            return
        entry = {"state": "sending", "destination_chat_id": config.error_destination_chat_id, "action": action}
        events[fingerprint] = entry
        diagnostic["events"] = events
        job["diagnostic_delivery"] = diagnostic
        self._persist_running(job)
        try:
            entry["message_id"] = send_message(config.error_destination_chat_id, _diagnostic_notice(job, error, action))
            entry["state"] = "confirmed"
        except TelegramDeliveryUncertain as exc:
            entry.update({"state": "uncertain", "error": _safe_error(exc)})
            log_event(self.runtime_root, "stream_quality_diagnostic_uncertain", job_id=job["job_id"], error=_safe_error(exc))
        except Exception as exc:
            entry.update({"state": "failed", "error": _safe_error(exc)})
            log_event(self.runtime_root, "stream_quality_diagnostic_failed", job_id=job["job_id"], error=_safe_error(exc))
        job["diagnostic_delivery"] = diagnostic
        self._persist_running(job)

    def _queue_quota(self, job: dict[str, Any], error: AGYQuotaExceeded) -> None:
        job = self._refresh_running(job)
        now = time.time()
        retry_at = max(now + 1, float(error.retry_at_epoch))
        job["quota_events"] = int(job.get("quota_events") or 0) + 1
        job.update({
            "last_error": _safe_error(error),
            "quota_pause_started_at_epoch": now,
            "quota_wait_until_epoch": retry_at,
            "failure_stage": str(job.get("stage") or "pipeline"),
        })
        quota_events = getattr(error, "quota_events", None)
        messages = [str(item.get("provider_message") or _safe_error(error)) for item in quota_events if isinstance(item, dict)] if isinstance(quota_events, list) else [_safe_error(error)]
        for message in messages:
            self._notify_diagnostic(job, message, f"ожидание квоты до {utc_now() if retry_at <= now else time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(retry_at))}")
        moved = self.store.move(
            job["job_id"], "running", "queued", next_attempt_at_epoch=retry_at,
            retry_scheduled_at_utc=utc_now(),
        )
        if moved is None:
            raise PipelineError(f"could not defer quota job {job['job_id']}")
        log_event(
            self.runtime_root, "stream_quality_agy_quota_deferred", job_id=job["job_id"],
            stage=job.get("stage"), account_id=error.account_id, retry_at_epoch=retry_at,
            parsed_reset_seconds=error.parsed_reset_seconds,
        )

    def _resume_quota_pause(self, job: dict[str, Any]) -> dict[str, Any]:
        started = job.get("quota_pause_started_at_epoch")
        if not isinstance(started, (int, float)):
            return job
        now = time.time()
        paused = max(0.0, now - float(started))
        deadline = job.get("global_deadline_at_epoch")
        if isinstance(deadline, (int, float)):
            job["global_deadline_at_epoch"] = float(deadline) + paused
        job["quota_paused_seconds_total"] = float(job.get("quota_paused_seconds_total") or 0) + paused
        job.pop("quota_pause_started_at_epoch", None)
        job.pop("quota_wait_until_epoch", None)
        self._persist_running(job)
        log_event(self.runtime_root, "stream_quality_agy_quota_resumed", job_id=job["job_id"], paused_seconds=round(paused, 3))
        return job

    def _queue_final_retry(self, job: dict[str, Any], error: str) -> bool:
        job = self._refresh_running(job)
        if int(job.get("final_retry_count") or 0) >= 1:
            return False
        stage = str(job.get("stage") or "pipeline")
        moved = self.store.move(
            job["job_id"],
            "running",
            "queued",
            stage=stage,
            final_retry_count=1,
            failure_stage=stage,
            last_error=error,
            processing_started_at_epoch=None,
            processing_started_at_utc=None,
            global_deadline_at_epoch=None,
            next_attempt_at_epoch=0,
            retry_scheduled_at_utc=utc_now(),
        )
        if moved is None:
            raise PipelineError(f"could not schedule final retry for {job['job_id']}")
        log_event(
            self.runtime_root,
            "stream_quality_final_retry_scheduled",
            job_id=job["job_id"],
            stage=stage,
        )
        return True

    def _queue_retry(self, job: dict[str, Any], error: str) -> None:
        job = self._refresh_running(job)
        config = self._config_for_job(job)
        stage = str(job.get("stage") or "pipeline")
        attempts = dict(job.get("stage_attempts") or {})
        attempt = int(attempts.get(stage) or 0) + 1
        attempts[stage] = attempt
        job["stage_attempts"] = attempts
        job["last_error"] = error
        self._notify_diagnostic(job, error, "повтор запланирован" if attempt < config.data["retry"]["max_attempts"] else "отчет недоступен")
        if attempt >= config.data["retry"]["max_attempts"]:
            if stage == "delivery":
                self._move_attention(job, "telegram_delivery_failed", error, stage_attempts=attempts)
                return
            if stage == "cleanup":
                self._move_attention(job, "cleanup_failed_after_delivery", error, stage_attempts=attempts)
                return
            if self._queue_final_retry(job, error):
                return
            job.update({
                "stage_attempts": attempts,
                "last_error": error,
                "partial": True,
                "failure_stage": stage,
            })
            self._set_stage(job, "delivery")
            self._deliver_or_finalize(job, error)
            return

        base_delay = config.retry_delays_seconds[attempt - 1]
        jitter = random.uniform(-config.data["retry"]["jitter_ratio"], config.data["retry"]["jitter_ratio"])
        delay = max(1, int(round(base_delay * (1 + jitter))))
        moved = self.store.move(
            job["job_id"],
            "running",
            "queued",
            stage=stage,
            stage_attempts=attempts,
            last_error=error,
            next_attempt_at_epoch=time.time() + delay,
            retry_scheduled_at_utc=utc_now(),
        )
        if moved is None:
            raise PipelineError(f"could not schedule retry for {job['job_id']}")
        log_event(
            self.runtime_root,
            "stream_quality_retry_scheduled",
            job_id=job["job_id"],
            stage=stage,
            attempt=attempt,
            delay_seconds=delay,
        )

    def _delivery(self, job: dict[str, Any]) -> dict[str, Any]:
        delivery = dict(job.get("delivery") or {})
        messages = delivery.get("messages")
        if not isinstance(messages, list):
            messages = [
                {"index": index, "state": "confirmed", "message_id": int(message_id)}
                for index, message_id in enumerate(delivery.get("message_ids") or [])
            ]
        delivery["messages"] = messages
        delivery["message_ids"] = [
            int(item["message_id"])
            for item in messages
            if isinstance(item, dict) and item.get("state") == "confirmed" and item.get("message_id")
        ]
        document = delivery.get("document")
        if not isinstance(document, dict):
            document_id = delivery.get("document_message_id")
            document = {
                "state": "confirmed" if document_id else "not_started",
                "message_id": int(document_id) if document_id else None,
            }
        delivery["document"] = document
        delivery.setdefault("state", "not_started")
        return delivery

    def _report_deliveries(self, job: dict[str, Any], config: StreamQualityConfig) -> dict[str, dict[str, Any]]:
        deliveries = job.get("report_deliveries")
        if isinstance(deliveries, dict):
            return {str(key): dict(value) for key, value in deliveries.items() if isinstance(value, dict)}
        # Legacy jobs use the original delivery shape for the primary recipient.
        legacy = self._delivery(job)
        primary = dict(legacy)
        primary["role"] = "primary"
        deliveries = {str(config.destination_chat_id): primary}
        job["report_deliveries"] = deliveries
        return deliveries

    @staticmethod
    def _recipient_state(deliveries: dict[str, dict[str, Any]], chat_id: int, role: str) -> dict[str, Any]:
        recipient = deliveries.setdefault(str(chat_id), {})
        recipient.setdefault("role", role)
        recipient.setdefault("messages", [])
        recipient.setdefault("message_ids", [])
        recipient.setdefault("document", {"state": "not_started", "message_id": None})
        recipient.setdefault("coach", {"state": "not_started", "messages": []})
        recipient.setdefault("state", "not_started")
        return recipient

    def _write_delivery_bundle(self, job: dict[str, Any], rich_html: str, report_path: Path, coach_path: Path | None = None) -> Path:
        bundle = self.runtime_root / "delivery_bundles" / str(job["job_id"])
        bundle.mkdir(parents=True, exist_ok=True)
        rich_path = bundle / "rich_html.html"
        document_path = bundle / "unified_report.xlsx"
        if not rich_path.exists():
            rich_path.write_text(rich_html, encoding="utf-8")
        if not document_path.exists():
            shutil.copy2(report_path, document_path)
        if coach_path and coach_path.exists():
            coach_bundle_path = bundle / "coach_report.json"
            if not coach_bundle_path.exists():
                shutil.copy2(coach_path, coach_bundle_path)
        manifest = {
            "schema_version": 1,
            "job_id": job["job_id"],
            "rich_html_sha256": hashlib.sha256(rich_path.read_bytes()).hexdigest(),
            "xlsx_sha256": hashlib.sha256(document_path.read_bytes()).hexdigest(),
        }
        write_json(bundle / "manifest.json", manifest)
        job["delivery_bundle"] = str(bundle)
        self._persist_running(job)
        return bundle

    def _delivery_bundle(self, job: dict[str, Any]) -> tuple[str, Path, dict[str, Any] | None] | None:
        candidate = str(job.get("delivery_bundle") or "").strip()
        bundle = Path(candidate) if candidate else self.runtime_root / "delivery_bundles" / str(job["job_id"])
        rich_path = bundle / "rich_html.html"
        report_path = bundle / "unified_report.xlsx"
        if not rich_path.exists() or not report_path.exists():
            return None
        coach_path = bundle / "coach_report.json"
        coach = read_json(coach_path) if coach_path.exists() else None
        return rich_path.read_text(encoding="utf-8").strip(), report_path, coach

    def _cleanup_bundle(self, job: dict[str, Any]) -> None:
        candidate = str(job.get("delivery_bundle") or "").strip()
        if not candidate:
            return
        bundle = Path(candidate)
        if bundle.is_dir() and self.runtime_root.resolve() in bundle.resolve().parents:
            shutil.rmtree(bundle)
        job.pop("delivery_bundle", None)

    @staticmethod
    def _has_ambiguous_delivery(delivery: dict[str, Any]) -> bool:
        primary_ambiguous = any(
            isinstance(item, dict) and item.get("state") == "sending"
            for item in delivery.get("messages") or []
        ) or delivery.get("document", {}).get("state") == "sending"
        coach = delivery.get("coach") or {}
        coach_ambiguous = coach.get("state") == "sending" or any(
            isinstance(item, dict) and item.get("state") == "sending"
            for item in coach.get("messages") or []
        )
        return primary_ambiguous or coach_ambiguous

    def _reset_known_failed_delivery(self, job: dict[str, Any], delivery: dict[str, Any]) -> None:
        for item in delivery.get("messages") or []:
            if isinstance(item, dict) and item.get("state") == "sending":
                item["state"] = "not_started"
        document = delivery.get("document")
        if isinstance(document, dict) and document.get("state") == "sending":
            document["state"] = "not_started"
        job["delivery"] = delivery
        self._persist_running(job)

    def _cleanup(self, job: dict[str, Any]) -> None:
        file_id = str(job["drive"]["drive_file_id"])
        ingest_dir = self.runtime_root / "work" / "ingest" / file_id
        ingest_state_path = ingest_dir / "state.json"

        # Delivery is already confirmed before cleanup starts. Reclaim local
        # media and reports first, while retaining the small ingest state file
        # needed to retry deletion of a controlled Drive copy.
        candidates = [
            _existing_output_dir(self.runtime_root, job),
            self.runtime_root / "work" / "duration_probe" / job["job_id"],
        ]
        runtime_resolved = self.runtime_root.resolve()
        removed: set[Path] = set()
        for candidate in candidates:
            if candidate is None or not candidate.exists():
                continue
            resolved = candidate.resolve()
            if runtime_resolved not in resolved.parents:
                raise PipelineError(f"refusing to clean path outside stream-quality runtime: {resolved}")
            if resolved in removed:
                continue
            shutil.rmtree(resolved)
            if resolved.exists():
                raise PipelineError(f"local cleanup did not remove {resolved}")
            removed.add(resolved)
        if ingest_dir.is_dir():
            for child in ingest_dir.iterdir():
                if child == ingest_state_path:
                    continue
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)

        if ingest_state_path.exists():
            ingest_state = read_json(ingest_state_path)
            if isinstance(ingest_state, dict):
                controlled = ingest_state.get("controlled_drive_copy") or {}
                if controlled and not ingest_state.get("controlled_copy_deleted"):
                    if ingest_state.get("status") != "fireflies_complete" or not ingest_state.get("transcript_id"):
                        raise PipelineError(
                            "controlled Drive copy is retained because Fireflies submission or transcript completion is uncertain"
                        )
                    write_json(ingest_state_path, cleanup_controlled_copy(ingest_state))
        if ingest_dir.exists():
            shutil.rmtree(ingest_dir)
            if ingest_dir.exists():
                raise PipelineError(f"local cleanup did not remove {ingest_dir}")
            removed.add(ingest_dir.resolve())
        log_event(self.runtime_root, "stream_quality_local_artifacts_cleaned", job_id=job["job_id"], paths=len(removed))

    def _cleanup_and_finalize(self, job: dict[str, Any]) -> None:
        job = self._refresh_running(job)
        try:
            self._cleanup(job)
        except Exception as exc:
            self._queue_retry(job, _safe_error(exc))
            return
        terminal_state = str(job.get("outcome_state") or "failed")
        if terminal_state not in {"completed", "completed_partial", "failed"}:
            raise PipelineError(f"invalid delivery outcome: {terminal_state}")
        self.store.move(
            job["job_id"],
            "running",
            terminal_state,
            delivery={**self._delivery(job), "state": "complete"},
            terminal_reason=(
                None if terminal_state == "completed"
                else "partial_delivery" if terminal_state == "completed_partial"
                else "pipeline_failed_before_report"
            ),
            last_error=job.get("outcome_error") if terminal_state != "completed" else None,
            completed_at_utc=utc_now(),
        )
        log_event(self.runtime_root, "stream_quality_job_delivered", job_id=job["job_id"], state=terminal_state)

    def _send_recipient_report(
        self,
        job: dict[str, Any],
        recipient: dict[str, Any],
        chat_id: int,
        rich_html: str,
        report_path: Path,
        thread_id: int | None,
        coach: dict[str, Any] | None = None,
    ) -> None:
        messages = recipient["messages"]
        while not messages:
            messages.append({"index": 0, "state": "not_started", "message_id": None, "format": "rich"})
        message = messages[0]
        if message.get("state") == "sending" or recipient["document"].get("state") == "sending":
            raise TelegramDeliveryUncertain("recipient delivery was in progress before retry")
        if message.get("state") != "confirmed":
            message["state"] = "sending"
            job["report_deliveries"][str(chat_id)] = recipient
            self._persist_running(job)
            message["message_id"] = send_rich_message(chat_id, rich_html, thread_id=thread_id)
            message["state"] = "confirmed"
            recipient["message_ids"] = [int(message["message_id"])]
            job["report_deliveries"][str(chat_id)] = recipient
            self._persist_running(job)
        document = recipient["document"]
        if document.get("state") != "confirmed":
            document["state"] = "sending"
            job["report_deliveries"][str(chat_id)] = recipient
            self._persist_running(job)
            document["message_id"] = send_document(
                chat_id, report_path, thread_id=thread_id, reply_to=int(recipient["message_ids"][0]),
            )
            document["state"] = "confirmed"
            recipient["state"] = "confirmed"
            job["report_deliveries"][str(chat_id)] = recipient
            self._persist_running(job)
        coach_state = recipient.setdefault("coach", {"state": "not_started", "messages": []})
        if coach_state.get("state") == "sending" or any(
            isinstance(item, dict) and item.get("state") == "sending"
            for item in coach_state.get("messages") or []
        ):
            raise TelegramDeliveryUncertain("coach delivery was in progress before retry")
        if coach and coach.get("generation_error"):
            coach_state["state"] = "failed"
            if not coach_state.get("error_notified") and chat_id == self._config_for_job(job).destination_chat_id:
                self._notify_diagnostic(job, str(coach["generation_error"]), "обучающий пост не отправлен")
                coach_state["error_notified"] = True
            job["report_deliveries"][str(chat_id)] = recipient
            self._persist_running(job)
            return
        chunks = _coach_delivery_chunks(coach)
        if chunks and coach_state.get("state") != "confirmed":
            messages = coach_state.setdefault("messages", [])
            for language, index, chunk in chunks:
                entry = next((item for item in messages if item.get("index") == index and item.get("language", "ru") == language), None)
                if entry is None:
                    entry = {
                        "language": language, "index": index,
                        "sha256": hashlib.sha256(chunk.encode("utf-8")).hexdigest(),
                        "state": "not_started", "message_id": None,
                    }
                    messages.append(entry)
                if entry.get("state") == "confirmed":
                    continue
                entry["state"] = "sending"
                job["report_deliveries"][str(chat_id)] = recipient
                self._persist_running(job)
                entry["message_id"] = send_message(chat_id, chunk, thread_id=thread_id, reply_to=int(document["message_id"]))
                entry["state"] = "confirmed"
                job["report_deliveries"][str(chat_id)] = recipient
                self._persist_running(job)
            coach_state["state"] = "confirmed"
            job["report_deliveries"][str(chat_id)] = recipient
            self._persist_running(job)

    def _cleanup_primary_then_queue_copy(self, job: dict[str, Any]) -> None:
        job = self._refresh_running(job)
        try:
            self._cleanup(job)
        except Exception as exc:
            self._set_stage(job, "cleanup_primary")
            self._queue_retry(job, _safe_error(exc))
            return
        config = self._config_for_job(job)
        if not config.report_copy_chat_ids:
            self._cleanup_bundle(job)
            self.store.move(job["job_id"], "running", "completed", completed_at_utc=utc_now(), report_outcome="completed")
            return
        moved = self.store.move(
            job["job_id"], "running", "queued", stage="delivery_copy", next_attempt_at_epoch=0,
            report_outcome="completed", primary_delivery="confirmed",
        )
        if moved is None:
            raise PipelineError(f"could not queue private delivery for {job['job_id']}")

    def _deliver_private_copy(self, job: dict[str, Any]) -> None:
        job = self._refresh_running(job)
        config = self._config_for_job(job)
        bundle = self._delivery_bundle(job)
        if bundle is None:
            self._move_attention(job, "private_copy_bundle_missing", "Primary report was delivered but delivery bundle is missing")
            return
        rich_html, report_path, coach = bundle
        deliveries = self._report_deliveries(job, config)
        job["report_deliveries"] = deliveries
        try:
            for chat_id in config.report_copy_chat_ids:
                recipient = self._recipient_state(deliveries, chat_id, "copy")
                self._send_recipient_report(job, recipient, chat_id, rich_html, report_path, None, coach)
        except TelegramDeliveryUncertain as exc:
            self._move_attention(job, "telegram_private_copy_uncertain", _safe_error(exc), report_deliveries=deliveries)
            return
        except Exception as exc:
            self._set_stage(job, "delivery_copy")
            self._queue_retry(job, _safe_error(exc))
            return
        self._cleanup_bundle(job)
        legacy = self._delivery(job)
        self.store.move(
            job["job_id"], "running", "completed", report_deliveries=deliveries,
            delivery={**legacy, "state": "complete"}, report_outcome="completed", completed_at_utc=utc_now(),
        )
        log_event(self.runtime_root, "stream_quality_job_delivered", job_id=job["job_id"], state="completed")

    def _deliver_or_finalize(self, job: dict[str, Any], error: str | None = None) -> None:
        job = self._refresh_running(job)
        config = self._config_for_job(job)
        output_dir = _existing_output_dir(self.runtime_root, job)
        manager_path = output_dir / "manager_report.json" if output_dir else None
        coach_path = output_dir / "coach_report.json" if output_dir else None
        report_path = output_dir / "unified_report.xlsx" if output_dir else None
        full_report = bool(manager_path and manager_path.exists() and report_path and report_path.exists() and not job.get("partial"))
        if not full_report:
            failure = error or str(job.get("last_error") or "unknown error")
            self._notify_diagnostic(job, failure, "отчет недоступен")
            job.update({"outcome_state": "failed", "outcome_error": failure, "partial": True})
            self._set_stage(job, "cleanup")
            self._cleanup_and_finalize(job)
            return

        manager = read_json(manager_path)
        rich_html = str(manager.get("rich_html") or "").strip()
        if not rich_html:
            raise PipelineError("manager report is empty")
        deliveries = self._report_deliveries(job, config)
        job["report_deliveries"] = deliveries
        primary = self._recipient_state(deliveries, config.destination_chat_id, "primary")
        try:
            self._send_recipient_report(
                job, primary, config.destination_chat_id, rich_html, report_path, config.destination_thread_id,
                read_json(coach_path) if coach_path and coach_path.exists() else None,
            )
            self._write_delivery_bundle(job, rich_html, report_path, coach_path)
        except TelegramDeliveryUncertain as exc:
            self._move_attention(job, "telegram_primary_delivery_uncertain", _safe_error(exc), report_deliveries=deliveries)
            return
        except Exception as exc:
            self._set_stage(job, "delivery_primary")
            self._queue_retry(job, _safe_error(exc))
            return

        job["delivery"] = primary  # legacy compatibility for existing job readers.
        job["report_outcome"] = "completed"
        self._persist_running(job)
        self._cleanup_primary_then_queue_copy(job)

    def _terminate_pipeline_process(self, process: multiprocessing.Process) -> None:
        if process.pid is None:
            return
        if os.name == "posix":
            try:
                if os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGTERM)
                else:
                    process.terminate()
            except OSError:
                process.terminate()
        else:
            process.terminate()
        process.join(timeout=5)
        if process.is_alive():
            if os.name == "posix":
                try:
                    if os.getpgid(process.pid) == process.pid:
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except OSError:
                    process.kill()
            else:
                process.kill()
            process.join(timeout=5)

    def _run_pipeline_with_deadline(self, job: dict[str, Any], config: StreamQualityConfig) -> tuple[Path, list[dict[str, Any]]]:
        remaining = float(job["global_deadline_at_epoch"]) - time.time()
        if remaining <= 0:
            raise JobDeadlineExceeded(_global_timeout_message(job))
        context = multiprocessing.get_context("fork" if os.name == "posix" else "spawn")
        parent_connection, child_connection = context.Pipe(duplex=False)
        process = context.Process(
            target=_pipeline_child,
            args=(
                str(self.runtime_root),
                str(job["job_id"]),
                str(job["drive"]["drive_file_url"]),
                dict(job["drive"]),
                float(job["global_deadline_at_epoch"]),
                list(config.data["google_sheets"]["editors"]),
                dict(config.data["agy_accounts"]),
                config.coach_report_enabled,
                child_connection,
            ),
            name=f"stream-quality-{job['job_id']}",
        )
        process.start()
        child_connection.close()
        process.join(timeout=remaining)
        if process.is_alive():
            self._terminate_pipeline_process(process)
            current = self._refresh_running(job)
            error = _global_timeout_message(current)
            _log_deadline_stage_failure(self.runtime_root, current, error)
            raise JobDeadlineExceeded(error)
        result: dict[str, Any] | None = None
        if parent_connection.poll():
            try:
                candidate = parent_connection.recv()
                result = candidate if isinstance(candidate, dict) else None
            except EOFError:
                result = None
        parent_connection.close()
        if not result:
            raise PipelineError(f"pipeline subprocess exited without a result (exit_code={process.exitcode})")
        if result.get("status") != "ok":
            failure_stage = result.get("failure_stage")
            if isinstance(failure_stage, str) and failure_stage:
                self._set_stage(self._refresh_running(job), failure_stage)
            if result.get("error_kind") == "agy_quota":
                quota_error = AGYQuotaExceeded(
                    str(result.get("account_id") or "unknown"),
                    str(result.get("error") or "AGY quota reached"),
                    float(result.get("retry_at_epoch") or time.time() + 60),
                    result.get("reset_seconds") if isinstance(result.get("reset_seconds"), int) else None,
                )
                quota_error.quota_events = result.get("quota_events") if isinstance(result.get("quota_events"), list) else []
                raise quota_error
            if result.get("error_kind") == "agy_auth":
                raise AGYAuthError(str(result.get("account_id") or "unknown"), str(result.get("error") or "AGY authentication failed"))
            raise PipelineError(str(result.get("error") or "pipeline subprocess failed"))
        events = result.get("quota_events") if isinstance(result.get("quota_events"), list) else []
        return Path(str(result["report_path"])), [item for item in events if isinstance(item, dict)]

    def _run_duration_with_deadline(self, job: dict[str, Any]) -> float:
        value = job["drive"].get("duration_millis")
        if isinstance(value, (int, float)) and value > 0:
            return float(value) / 1000
        remaining = float(job["global_deadline_at_epoch"]) - time.time()
        if remaining <= 0:
            raise JobDeadlineExceeded(_global_timeout_message(job))
        context = multiprocessing.get_context("fork" if os.name == "posix" else "spawn")
        parent_connection, child_connection = context.Pipe(duplex=False)
        process = context.Process(
            target=_duration_probe_child,
            args=(str(self.runtime_root), dict(job), child_connection),
            name=f"stream-quality-duration-{job['job_id']}",
        )
        process.start()
        child_connection.close()
        process.join(timeout=remaining)
        if process.is_alive():
            self._terminate_pipeline_process(process)
            current = self._refresh_running(job)
            error = _global_timeout_message(current, " during duration probe")
            _log_deadline_stage_failure(self.runtime_root, current, error)
            raise JobDeadlineExceeded(error)
        result: dict[str, Any] | None = None
        if parent_connection.poll():
            try:
                candidate = parent_connection.recv()
                result = candidate if isinstance(candidate, dict) else None
            except EOFError:
                result = None
        parent_connection.close()
        if not result:
            raise PipelineError(f"duration subprocess exited without a result (exit_code={process.exitcode})")
        if result.get("status") != "ok":
            raise PipelineError(str(result.get("error") or "duration probe failed"))
        return float(result["duration_seconds"])

    def _prepare_partial_delivery(self, job: dict[str, Any], error: str) -> None:
        job = self._refresh_running(job)
        job.update({
            "partial": True,
            "last_error": error,
            "failure_stage": str(job.get("stage") or "pipeline"),
        })
        self._set_stage(job, "delivery")
        self._deliver_or_finalize(job, error)

    def _ensure_processing_window(self, job: dict[str, Any], config: StreamQualityConfig) -> dict[str, Any]:
        """Start the configured processing budget at the first actual worker claim.

        ``created_at`` is deliberately not used: it includes arbitrary queue
        wait time. Legacy queued jobs lacking the new marker receive a fresh
        processing window on their first claim after this change.
        """
        started = job.get("processing_started_at_epoch")
        deadline = job.get("global_deadline_at_epoch")
        if isinstance(started, (int, float)) and isinstance(deadline, (int, float)):
            return job
        now = time.time()
        job.update({
            "processing_started_at_epoch": now,
            "processing_started_at_utc": utc_now(),
            "global_deadline_at_epoch": now + config.data["global_timeout_seconds"],
        })
        self._persist_running(job)
        log_event(
            self.runtime_root,
            "stream_quality_processing_window_started",
            job_id=job["job_id"],
            global_deadline_at_epoch=job["global_deadline_at_epoch"],
        )
        return job

    def process(self, job: dict[str, Any]) -> None:
        job = self._refresh_running(job)
        job = self._resume_quota_pause(job)
        job = self._refresh_final_retry_timeout(job)
        config = self._config_for_job(job)
        if job.get("stage") == "delivery_copy":
            self._deliver_private_copy(job)
            return
        if job.get("stage") == "cleanup_primary":
            self._cleanup_primary_then_queue_copy(job)
            return
        if job.get("stage") == "cleanup":
            self._cleanup_and_finalize(job)
            return
        if job.get("stage") not in {"delivery", "delivery_primary"}:
            job = self._ensure_processing_window(job, config)
            if time.time() >= float(job["global_deadline_at_epoch"]):
                error = _global_timeout_message(job)
                if self._queue_final_retry(job, error):
                    return
                self._prepare_partial_delivery(job, error)
                return
        try:
            if job.get("stage") in {"delivery", "delivery_primary"}:
                self._deliver_or_finalize(job, str(job.get("last_error") or "") or None)
                return
            if job.get("stage") == "duration_probe":
                duration_minutes = self._run_duration_with_deadline(job) / 60
                minimum = config.data["duration_minutes"]["min"]
                maximum = config.data["duration_minutes"]["max"]
                if not minimum <= duration_minutes <= maximum:
                    self.store.move(
                        job["job_id"],
                        "running",
                        "skipped",
                        stage="skipped_duration",
                        duration_minutes=round(duration_minutes, 3),
                        terminal_reason="duration_out_of_range",
                    )
                    log_event(self.runtime_root, "stream_quality_job_skipped_duration", job_id=job["job_id"], duration_minutes=duration_minutes)
                    return
                job["duration_minutes"] = round(duration_minutes, 3)
                self._set_stage(job, "pipeline")

            pipeline_result = self._run_pipeline_with_deadline(job, config)
            output, quota_events = pipeline_result if isinstance(pipeline_result, tuple) else (pipeline_result, [])
            job = self._refresh_running(job)
            for event in quota_events:
                message = str(event.get("provider_message") or "AGY quota reached")
                self._notify_diagnostic(job, message, "квота AGY: запрос продолжен через другой аккаунт")
            job["output_dir"] = str(output.parent)
            self._set_stage(job, "delivery")
            self._deliver_or_finalize(job)
        except AGYQuotaExceeded as exc:
            self._queue_quota(job, exc)
        except AGYAuthError as exc:
            self._queue_retry(job, _safe_error(exc))
        except JobDeadlineExceeded as exc:
            job = self._refresh_running(job)
            if not self._queue_final_retry(job, _safe_error(exc)):
                self._prepare_partial_delivery(job, _safe_error(exc))
        except Exception as exc:
            job = self._refresh_running(job)
            output_dir = _existing_output_dir(self.runtime_root, job)
            if output_dir:
                job["output_dir"] = str(output_dir)
                self._persist_running(job)
            self._queue_retry(job, _safe_error(exc))

    def preflight(self) -> dict[str, Any]:
        from .pipeline import preflight as pipeline_preflight
        from .scanner import validate_sources

        config = self._load_current_config()
        destinations = {
            "primary": verify_destination(config.destination_chat_id, thread_id=config.destination_thread_id),
            "error": verify_destination(config.error_destination_chat_id),
            "copies": [verify_destination(chat_id) for chat_id in config.report_copy_chat_ids],
        }
        return {
            "pipeline": pipeline_preflight(config.data["agy_accounts"]),
            "sources": validate_sources(config),
            "destinations": destinations,
        }

    def run_forever(self) -> None:
        config = self._load_current_config()
        if config.data["worker_concurrency"] != 1:
            raise PipelineError("stream-quality worker_concurrency must remain 1")
        self.recover()
        log_event(self.runtime_root, "stream_quality_worker_started")
        while True:
            config = self._load_current_config()
            configure_agy_accounts(config.data["agy_accounts"])
            if not config.enabled:
                time.sleep(5)
                continue
            available_at = next_available_at_epoch()
            if available_at is None or available_at > time.time():
                delay = 20 * 60 if available_at is None else max(1, min(20 * 60, available_at - time.time()))
                time.sleep(delay)
                continue
            job = self.store.claim()
            if job is None:
                time.sleep(5)
                continue
            try:
                self.process(job)
            except Exception as exc:
                error = _safe_error(exc)
                log_event(
                    self.runtime_root,
                    "stream_quality_worker_unhandled_error",
                    job_id=job.get("job_id"),
                    error=error,
                )
                try:
                    self._queue_retry(job, error)
                except Exception as retry_error:
                    log_event(
                        self.runtime_root,
                        "stream_quality_retry_failed",
                        job_id=job.get("job_id"),
                        error=_safe_error(retry_error),
                    )
