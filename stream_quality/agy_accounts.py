"""Isolated AGY account scheduling and quota-aware CLI execution."""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .job_store import atomic_write_json, utc_now
from .runtime import agy_command, agy_environment, _environment_value


_RESET_PART = re.compile(r"(?:(\d+)\s*(w|d|h|m|s))", re.IGNORECASE)
_RESET_MESSAGE = re.compile(r"resets?\s+in\s+([^.;\n]+)", re.IGNORECASE)
_QUOTA_MARKERS = ("individual quota reached", "quota reached", "rate limit reached")
_AUTH_MARKERS = ("authentication failed", "not logged in", "login required", "unauthorized")
_PROCESS_LOCK = threading.RLock()
_SETTINGS: dict[str, Any] = {}
_QUOTA_EVENTS: list[dict[str, Any]] = []
# The pipeline intentionally runs independent AGY analyses concurrently. Keep
# that throughput while preventing an unbounded number of CLI processes.
MAX_PARALLEL_AGY_REQUESTS = 2
_AGY_REQUEST_SEMAPHORE = threading.BoundedSemaphore(MAX_PARALLEL_AGY_REQUESTS)


class AgyAccountError(RuntimeError):
    pass


class AGYQuotaExceeded(AgyAccountError):
    def __init__(self, account_id: str, message: str, retry_at_epoch: float, reset_seconds: int | None):
        super().__init__(message)
        self.account_id = account_id
        self.provider_message = message
        self.retry_at_epoch = retry_at_epoch
        self.parsed_reset_seconds = reset_seconds


class AGYAuthError(AgyAccountError):
    def __init__(self, account_id: str, message: str):
        super().__init__(message)
        self.account_id = account_id
        self.provider_message = message


@dataclass(frozen=True)
class AgyRunResult:
    completed: subprocess.CompletedProcess[str]
    account_id: str
    failover_from: str | None = None
    transport: str = "cli"
    effective_model: str | None = None


def configure_agy_accounts(settings: dict[str, Any] | None) -> None:
    global _SETTINGS, _QUOTA_EVENTS
    _SETTINGS = dict(settings or {})
    _QUOTA_EVENTS = []


def drain_quota_events() -> list[dict[str, Any]]:
    global _QUOTA_EVENTS
    with _PROCESS_LOCK:
        events = list(_QUOTA_EVENTS)
        _QUOTA_EVENTS = []
        return events


def _accounts() -> list[str]:
    configured = _SETTINGS.get("accounts")
    if isinstance(configured, list):
        ids = [str(item.get("id") or "").strip() for item in configured if isinstance(item, dict)]
        ids = [item for item in ids if item]
        if ids:
            return ids
    return ["primary"]


def _rotation() -> list[str]:
    accounts = _accounts()
    if _SETTINGS.get("strategy") == "quota_failover":
        return accounts
    weights = _SETTINGS.get("weights") if isinstance(_SETTINGS.get("weights"), dict) else {}
    result: list[str] = []
    for account_id in sorted(accounts, key=lambda item: (-int(weights.get(item, 1) or 1), item)):
        weight = int(weights.get(account_id, 1) or 1)
        result.extend([account_id] * max(1, weight))
    return result or ["primary"]


def _runtime_root() -> Path:
    configured = os.environ.get("STREAM_QUALITY_RUNTIME_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "runtime" / "stream_quality"


def _state_path() -> Path:
    return _runtime_root() / "agy_accounts_state.json"


def _default_state() -> dict[str, Any]:
    return {"schema_version": 1, "rotation_index": 0, "accounts": {}}


@contextmanager
def _locked_state() -> Any:
    """Use a process lock on Linux and a thread lock everywhere else."""
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _PROCESS_LOCK:
        lock_path = path.with_suffix(".lock")
        with lock_path.open("a+", encoding="utf-8") as stream:
            try:
                import fcntl  # type: ignore[import-not-found]
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            except ImportError:
                fcntl = None  # type: ignore[assignment]
            try:
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                    state = value if isinstance(value, dict) else _default_state()
                except (OSError, json.JSONDecodeError):
                    state = _default_state()
                state.setdefault("accounts", {})
                yield state
                atomic_write_json(path, state)
            finally:
                if "fcntl" in locals() and fcntl is not None:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def parse_quota_reset_seconds(message: str) -> int | None:
    match = _RESET_MESSAGE.search(message)
    if not match:
        return None
    total = 0
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    for number, unit in _RESET_PART.findall(match.group(1)):
        total += int(number) * multipliers[unit.lower()]
    return total or None


def _error_detail(completed: subprocess.CompletedProcess[str]) -> str:
    pieces = [completed.stdout or "", completed.stderr or ""]
    return " ".join(piece.strip() for piece in pieces if piece.strip())[:2_000]


def _is_quota(detail: str) -> bool:
    lowered = detail.casefold()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def _is_auth(detail: str) -> bool:
    lowered = detail.casefold()
    return any(marker in lowered for marker in _AUTH_MARKERS)


def _account_record(state: dict[str, Any], account_id: str) -> dict[str, Any]:
    accounts = state.setdefault("accounts", {})
    record = accounts.setdefault(account_id, {})
    record.setdefault("state", "ready")
    record.setdefault("quota_retry_at_epoch", None)
    record.setdefault("lease_until_epoch", 0)
    record.setdefault("unknown_quota_events", 0)
    return record


def _reserve_account(excluded: set[str]) -> str | None:
    now = time.time()
    with _locked_state() as state:
        rotation = _rotation()
        priority = _SETTINGS.get("strategy") == "quota_failover"
        if priority and _account_record(state, rotation[0]).get("state") == "disabled":
            return None
        start = 0 if priority else int(state.get("rotation_index") or 0) % len(rotation)
        for offset in range(len(rotation)):
            index = (start + offset) % len(rotation)
            account_id = rotation[index]
            if account_id in excluded:
                continue
            record = _account_record(state, account_id)
            if record.get("state") == "disabled":
                continue
            retry_at = float(record.get("quota_retry_at_epoch") or 0)
            # ``lease_until_epoch`` is retained as diagnostic/runtime state,
            # but it must not make an account unavailable: the pipeline can
            # legitimately issue up to two concurrent requests through one
            # authenticated profile.
            if retry_at > now:
                continue
            record.update({"state": "ready", "lease_until_epoch": 0, "updated_at_utc": utc_now()})
            state["rotation_index"] = (index + 1) % len(rotation)
            return account_id
    return None


def _release(account_id: str, *, successful: bool = False) -> None:
    with _locked_state() as state:
        record = _account_record(state, account_id)
        record["lease_until_epoch"] = 0
        if successful:
            record["unknown_quota_events"] = 0
        record["updated_at_utc"] = utc_now()


def _mark_quota(account_id: str, detail: str) -> AGYQuotaExceeded:
    parsed = parse_quota_reset_seconds(detail)
    now = time.time()
    with _locked_state() as state:
        record = _account_record(state, account_id)
        unknown_events = int(record.get("unknown_quota_events") or 0) + (0 if parsed else 1)
        record["unknown_quota_events"] = unknown_events
        fallback_minutes = 60 + max(0, unknown_events - 1) * 20
        reset_seconds = parsed if parsed is not None else fallback_minutes * 60 + random.randint(0, 10 * 60)
        retry_at = now + reset_seconds
        record.update({
            "state": "cooldown", "quota_retry_at_epoch": retry_at,
            "lease_until_epoch": 0, "last_error": detail[:500], "updated_at_utc": utc_now(),
        })
    with _PROCESS_LOCK:
        _QUOTA_EVENTS.append({
            "account_id": account_id, "provider_message": detail[:1_000],
            "retry_at_epoch": retry_at, "parsed_reset_seconds": parsed,
        })
    return AGYQuotaExceeded(account_id, detail, retry_at, parsed)


def _mark_auth(account_id: str, detail: str) -> AGYAuthError:
    with _locked_state() as state:
        record = _account_record(state, account_id)
        record.update({"state": "disabled", "lease_until_epoch": 0, "last_error": detail[:500], "updated_at_utc": utc_now()})
    return AGYAuthError(account_id, detail)


def reset_account(account_id: str) -> dict[str, Any]:
    if account_id not in _accounts():
        raise ValueError(f"unknown AGY account: {account_id}")
    with _locked_state() as state:
        record = _account_record(state, account_id)
        record.update({
            "state": "ready",
            "quota_retry_at_epoch": None,
            "lease_until_epoch": 0,
            "unknown_quota_events": 0,
            "last_error": None,
            "updated_at_utc": utc_now(),
        })
        return json.loads(json.dumps(record))


def account_status() -> dict[str, Any]:
    with _locked_state() as state:
        return json.loads(json.dumps(state))


def next_available_at_epoch() -> float | None:
    now = time.time()
    with _locked_state() as state:
        if _SETTINGS.get("strategy") == "quota_failover" and _account_record(state, _accounts()[0]).get("state") == "disabled":
            return None
        candidates: list[float] = []
        for account_id in _accounts():
            record = _account_record(state, account_id)
            if record.get("state") != "disabled" and float(record.get("quota_retry_at_epoch") or 0) <= now:
                return now
            retry_at = float(record.get("quota_retry_at_epoch") or 0)
            if record.get("state") != "disabled" and retry_at > now:
                candidates.append(retry_at)
        return min(candidates) if candidates else None


def run_agy(arguments: list[str], *, timeout: float, image: Path | None = None) -> AgyRunResult:
    """Run one AGY request through the weighted, quota-aware account selector."""
    with _AGY_REQUEST_SEMAPHORE:
        transport = _environment_value("AGY_TRANSPORT") or "cli"
        if transport not in {"cli", "omniroute"}:
            raise ValueError("AGY_TRANSPORT must be cli or omniroute")
        excluded: set[str] = set()
        failover_from: str | None = None
        latest_quota: AGYQuotaExceeded | None = None
        for _ in range(2):
            account_id = _reserve_account(excluded)
            if account_id is None:
                if latest_quota is not None:
                    raise latest_quota
                retry_at = next_available_at_epoch()
                if retry_at is None:
                    raise AGYAuthError("none", "No authenticated AGY account is available")
                raise AGYQuotaExceeded("none", "No AGY account is currently available", retry_at, None)
            try:
                if transport == "omniroute":
                    from .omniroute import invoke
                    completed = invoke(arguments, account_id, timeout, image)
                else:
                    completed = subprocess.run(
                        [*agy_command(account_id), *arguments], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=timeout, env=agy_environment(account_id),
                    )
            except Exception:
                _release(account_id)
                raise
            detail = _error_detail(completed)
            quota_error = "individual quota reached" in detail.casefold() if transport == "omniroute" else _is_quota(detail)
            if completed.returncode and quota_error:
                latest_quota = _mark_quota(account_id, detail)
                excluded.add(account_id)
                failover_from = account_id
                continue
            if completed.returncode and _is_auth(detail):
                auth_error = _mark_auth(account_id, detail)
                if _SETTINGS.get("strategy") == "quota_failover":
                    raise auth_error
                excluded.add(account_id)
                if failover_from is None:
                    failover_from = account_id
                continue
            _release(account_id, successful=True)
            effective_model = _environment_value("OMNIROUTE_MODEL") if transport == "omniroute" else None
            return AgyRunResult(completed=completed, account_id=account_id, failover_from=failover_from, transport=transport, effective_model=effective_model or None)
        if latest_quota is not None:
            retry_at = next_available_at_epoch()
            if retry_at is not None:
                latest_quota.retry_at_epoch = retry_at
            raise latest_quota
        raise AGYAuthError("none", "No authenticated AGY account is available")
