"""Validated, hot-reloadable configuration for the stream-quality subsystem."""
from __future__ import annotations

import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .language_detection import detect_transcript_language


class StreamQualityConfigError(ValueError):
    pass


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise StreamQualityConfigError(f"{label} must be a positive integer")
    return value


def _nonnegative_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise StreamQualityConfigError(f"{label} must be a non-negative number")
    return float(value)


RETENTION_DEFAULTS = {
    "enabled": False,
    "minimum_free_mb": 1536,
    "target_free_mb": 2560,
    "minimum_delete_age_minutes": 15,
    "queued_media_hours": 6,
    "rules": {
        "work_media": {"max_age_hours": 6, "max_mb": 256},
        "output_media": {"max_age_hours": 1, "max_mb": 256},
        "output_artifacts": {"max_age_hours": 168, "max_mb": 64},
        "fireflies_cache": {"max_age_hours": 720, "max_mb": 100},
        "delivery_bundles": {"max_age_hours": 168, "max_mb": 25},
        "logs": {"max_age_hours": 336, "max_mb": 10},
        "report_replays": {"max_age_hours": 168, "max_mb": 25},
        "backups": {"max_age_hours": 336, "max_mb": 20},
        "legacy_exports": {"max_age_hours": 720, "max_mb": 64},
        "live_meet_audit": {"max_age_hours": 720, "max_mb": 20},
        "temporary_files": {"max_age_hours": 1, "max_mb": 5},
    },
}

STREAMER_NAMES_BY_FOLDER_ID = {
    "demo_folder_01": "Apple Live",
    "demo_folder_02": "Microsoft Live",
    "demo_folder_03": "Amazon Live",
    "demo_folder_04": "Samsung Live",
    "demo_folder_05": "Sony Live",
    "demo_folder_06": "Adobe Live",
    "demo_folder_07": "Intel Live",
    "demo_folder_08": "Dell Live",
    "demo_folder_09": "Lenovo Live",
    "demo_folder_10": "Nokia Live",
    "demo_folder_11": "Cisco Live",
}


def streamer_name(source: dict[str, Any]) -> str:
    folder_id = str(source.get("folder_id") or "")
    return STREAMER_NAMES_BY_FOLDER_ID.get(
        folder_id,
        str(source.get("folder_name") or "—"),
    )


STREAMER_LANGUAGES_BY_FOLDER_ID = {
    "demo_folder_09": "es",
    "demo_language_01": "es",
    "demo_language_02": "es",
    "demo_folder_03": "es",
    "demo_folder_07": "id",
}


def resolve_streamer_language(
    folder_id: str,
    transcript: dict[str, Any],
    runtime_root: Path,
    detect: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[str | None, str]:
    """Return the streamer's language once, then reuse it without re-detection."""
    pinned = STREAMER_LANGUAGES_BY_FOLDER_ID.get(str(folder_id))
    if pinned:
        return pinned, "pinned"
    state_path = runtime_root / "streamer_languages.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    languages = state.get("languages") if isinstance(state, dict) else None
    persisted = languages.get(str(folder_id)) if isinstance(languages, dict) else None
    if isinstance(persisted, str) and persisted:
        return persisted, "persisted"
    detect = detect_transcript_language if detect is None else detect
    detected = detect(transcript)
    language = detected.get("language")
    if isinstance(language, str) and language:
        state["languages"] = {**(languages if isinstance(languages, dict) else {}), str(folder_id): language}
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = state_path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(state_path)
        except OSError:
            pass
        return language, "detected"
    return None, "undetected"

def _chat_id(value: Any, label: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise StreamQualityConfigError(f"{label} must be a Telegram chat ID") from exc
    if parsed == 0:
        raise StreamQualityConfigError(f"{label} must not be zero")
    return parsed


@dataclass(frozen=True)
class StreamQualityConfig:
    path: Path
    data: dict[str, Any]

    @property
    def enabled(self) -> bool:
        return bool(self.data["enabled"])

    @property
    def destination_chat_id(self) -> int:
        return int(self.data["destination_chat_id"])

    @property
    def destination_thread_id(self) -> int | None:
        value = self.data.get("destination_thread_id")
        return int(value) if value is not None else None

    @property
    def error_destination_chat_id(self) -> int:
        return int(self.data["error_destination_chat_id"])

    @property
    def report_copy_chat_ids(self) -> list[int]:
        return [int(value) for value in self.data["report_copy_chat_ids"]]

    @property
    def coach_report_enabled(self) -> bool:
        return bool(self.data.get("coach_report_enabled", False))

    @property
    def folders(self) -> list[dict[str, str]]:
        return deepcopy(self.data["watched_folders"])

    @property
    def retry_delays_seconds(self) -> list[int]:
        return list(self.data["retry"]["delays_seconds"])

    def snapshot(self) -> dict[str, Any]:
        return deepcopy(self.data)


def validate_config(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise StreamQualityConfigError("stream quality config must be an object")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise StreamQualityConfigError("enabled must be boolean")
    destination_chat_id = _chat_id(value.get("destination_chat_id"), "destination_chat_id")
    thread_raw = value.get("destination_thread_id")
    destination_thread_id = None if thread_raw is None else _positive_int(thread_raw, "destination_thread_id")
    error_destination_chat_id = _chat_id(value.get("error_destination_chat_id"), "error_destination_chat_id")
    copy_raw = value.get("report_copy_chat_ids")
    if not isinstance(copy_raw, list):
        raise StreamQualityConfigError("report_copy_chat_ids must be a list")
    report_copy_chat_ids = list(dict.fromkeys(_chat_id(item, "report_copy_chat_ids") for item in copy_raw))
    if destination_chat_id in report_copy_chat_ids:
        raise StreamQualityConfigError("report_copy_chat_ids must not include destination_chat_id")
    coach_report_enabled = value.get("coach_report_enabled", False)
    if not isinstance(coach_report_enabled, bool):
        raise StreamQualityConfigError("coach_report_enabled must be boolean")

    agy_raw = value.get("agy_accounts", {})
    if not isinstance(agy_raw, dict):
        raise StreamQualityConfigError("agy_accounts must be an object")
    strategy = agy_raw.get("strategy", "weighted")
    if strategy not in {"weighted", "quota_failover"}:
        raise StreamQualityConfigError("agy_accounts.strategy must be weighted or quota_failover")
    accounts_raw = agy_raw.get("accounts", [{"id": "primary"}])
    if not isinstance(accounts_raw, list) or not accounts_raw:
        raise StreamQualityConfigError("agy_accounts.accounts must be a non-empty list")
    account_ids: list[str] = []
    for item in accounts_raw:
        if not isinstance(item, dict):
            raise StreamQualityConfigError("agy_accounts.accounts entries must be objects")
        account_id = str(item.get("id") or "").strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", account_id):
            raise StreamQualityConfigError("agy_accounts account id is invalid")
        if account_id in account_ids:
            raise StreamQualityConfigError(f"duplicate AGY account id: {account_id}")
        account_ids.append(account_id)
    weights_raw = agy_raw.get("weights", {account_id: 1 for account_id in account_ids})
    if not isinstance(weights_raw, dict):
        raise StreamQualityConfigError("agy_accounts.weights must be an object")
    weights = {account_id: _positive_int(weights_raw.get(account_id, 1), f"agy_accounts.weights.{account_id}") for account_id in account_ids}

    duration = value.get("duration_minutes")
    if not isinstance(duration, dict):
        raise StreamQualityConfigError("duration_minutes must be an object")
    duration_min = _positive_int(duration.get("min"), "duration_minutes.min")
    duration_max = _positive_int(duration.get("max"), "duration_minutes.max")
    if duration_min >= duration_max:
        raise StreamQualityConfigError("duration_minutes.min must be below duration_minutes.max")

    folders = value.get("watched_folders")
    if not isinstance(folders, list) or not folders:
        raise StreamQualityConfigError("watched_folders must be a non-empty list")
    normalized_folders: list[dict[str, str]] = []
    folder_ids: set[str] = set()
    for index, item in enumerate(folders):
        if not isinstance(item, dict):
            raise StreamQualityConfigError(f"watched_folders[{index}] must be an object")
        folder_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        if not folder_id or not name:
            raise StreamQualityConfigError(f"watched_folders[{index}] requires id and name")
        if folder_id in folder_ids:
            raise StreamQualityConfigError(f"duplicate watched folder ID: {folder_id}")
        folder_ids.add(folder_id)
        normalized_folders.append({"id": folder_id, "name": name})

    retry = value.get("retry")
    if not isinstance(retry, dict):
        raise StreamQualityConfigError("retry must be an object")
    max_attempts = _positive_int(retry.get("max_attempts"), "retry.max_attempts")
    if max_attempts != 3:
        raise StreamQualityConfigError("retry.max_attempts must be exactly 3")
    delays = retry.get("delays_seconds")
    if not isinstance(delays, list) or len(delays) != max_attempts - 1:
        raise StreamQualityConfigError("retry.delays_seconds must contain two retry delays")
    normalized_delays = [_positive_int(item, "retry.delays_seconds") for item in delays]
    jitter = retry.get("jitter_ratio", 0.2)
    if isinstance(jitter, bool) or not isinstance(jitter, (int, float)) or not 0 <= float(jitter) <= 1:
        raise StreamQualityConfigError("retry.jitter_ratio must be between 0 and 1")

    sheets = value.get("google_sheets", {})
    if not isinstance(sheets, dict) or not isinstance(sheets.get("editors"), list):
        raise StreamQualityConfigError("google_sheets.editors must be a list")
    editors = list(dict.fromkeys(str(item).strip().lower() for item in sheets["editors"] if str(item).strip()))
    if not editors:
        raise StreamQualityConfigError("google_sheets.editors must contain at least one email")

    scan_interval = _positive_int(value.get("scan_interval_seconds", 300), "scan_interval_seconds")
    if scan_interval != 300:
        raise StreamQualityConfigError("scan_interval_seconds must be exactly 300")

    worker_concurrency = _positive_int(value.get("worker_concurrency", 1), "worker_concurrency")
    if worker_concurrency != 1:
        raise StreamQualityConfigError("worker_concurrency must be exactly 1")

    retention_raw = value.get("retention", RETENTION_DEFAULTS)
    if not isinstance(retention_raw, dict):
        raise StreamQualityConfigError("retention must be an object")
    retention_enabled = retention_raw.get("enabled", RETENTION_DEFAULTS["enabled"])
    if not isinstance(retention_enabled, bool):
        raise StreamQualityConfigError("retention.enabled must be boolean")
    minimum_free_mb = _nonnegative_number(
        retention_raw.get("minimum_free_mb", RETENTION_DEFAULTS["minimum_free_mb"]),
        "retention.minimum_free_mb",
    )
    target_free_mb = _nonnegative_number(
        retention_raw.get("target_free_mb", RETENTION_DEFAULTS["target_free_mb"]),
        "retention.target_free_mb",
    )
    if target_free_mb < minimum_free_mb:
        raise StreamQualityConfigError("retention.target_free_mb must be at least minimum_free_mb")
    minimum_delete_age_minutes = _nonnegative_number(
        retention_raw.get("minimum_delete_age_minutes", RETENTION_DEFAULTS["minimum_delete_age_minutes"]),
        "retention.minimum_delete_age_minutes",
    )
    queued_media_hours = _nonnegative_number(
        retention_raw.get("queued_media_hours", RETENTION_DEFAULTS["queued_media_hours"]),
        "retention.queued_media_hours",
    )
    rules_raw = retention_raw.get("rules", {})
    if not isinstance(rules_raw, dict):
        raise StreamQualityConfigError("retention.rules must be an object")
    retention_rules: dict[str, dict[str, float]] = {}
    for name, defaults in RETENTION_DEFAULTS["rules"].items():
        rule = rules_raw.get(name, defaults)
        if not isinstance(rule, dict):
            raise StreamQualityConfigError(f"retention.rules.{name} must be an object")
        retention_rules[name] = {
            "max_age_hours": _nonnegative_number(
                rule.get("max_age_hours", defaults["max_age_hours"]),
                f"retention.rules.{name}.max_age_hours",
            ),
            "max_mb": _nonnegative_number(
                rule.get("max_mb", defaults["max_mb"]),
                f"retention.rules.{name}.max_mb",
            ),
        }

    return {
        "schema_version": 2,
        "enabled": enabled,
        "destination_chat_id": destination_chat_id,
        "destination_thread_id": destination_thread_id,
        "error_destination_chat_id": error_destination_chat_id,
        "report_copy_chat_ids": report_copy_chat_ids,
        "coach_report_enabled": coach_report_enabled,
        "scan_interval_seconds": scan_interval,
        "duration_minutes": {"min": duration_min, "max": duration_max},
        "stability_observations": _positive_int(value.get("stability_observations", 2), "stability_observations"),
        "global_timeout_seconds": _positive_int(value.get("global_timeout_seconds", 90 * 60), "global_timeout_seconds"),
        "worker_concurrency": worker_concurrency,
        "retry": {
            "max_attempts": max_attempts,
            "delays_seconds": normalized_delays,
            "jitter_ratio": float(jitter),
        },
        "agy_accounts": {"accounts": [{"id": account_id} for account_id in account_ids], "weights": weights, "strategy": strategy},
        "watched_folders": normalized_folders,
        "google_sheets": {"editors": editors},
        "retention": {
            "enabled": retention_enabled,
            "minimum_free_mb": minimum_free_mb,
            "target_free_mb": target_free_mb,
            "minimum_delete_age_minutes": minimum_delete_age_minutes,
            "queued_media_hours": queued_media_hours,
            "rules": retention_rules,
        },
    }


def load_config(path: Path) -> StreamQualityConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise StreamQualityConfigError(f"stream quality config does not exist: {path}") from exc
    except json.JSONDecodeError as exc:
        raise StreamQualityConfigError(f"stream quality config is invalid JSON: {exc}") from exc
    return StreamQualityConfig(path=path, data=validate_config(raw))
