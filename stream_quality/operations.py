from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


_LOG_LOCK = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def log_event(root: Path, event: str, **fields: Any) -> None:
    directory = root / "logs" / "daemon"
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    payload = {"timestamp": now.isoformat(), "event": event, **fields}
    path = directory / f"{now:%Y-%m-%d}.jsonl"
    with _LOG_LOCK, path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    cutoff = now - timedelta(days=30)
    for candidate in directory.glob("????-??-??.jsonl"):
        try:
            if datetime.strptime(candidate.stem, "%Y-%m-%d").replace(tzinfo=timezone.utc) < cutoff:
                candidate.unlink()
        except (ValueError, OSError):
            pass


def write_health(root: Path, **fields: Any) -> None:
    path = root / "work" / "daemon" / "health.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"heartbeat": utc_now(), **fields}, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
