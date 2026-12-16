"""Aggregate the actual model-call usage retained by the production artifacts."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .analysis import DS_DELIVERY_PROMPT_VERSION, DS_SETUP_PROMPT_VERSION
from .core import PipelineError, read_json, write_json


TEXT_ARTIFACTS = (
    ("translation.json", "Перевод"),
    ("cta_annotation.json", "CTA · текст"),
    ("negative_annotation.json", "Негатив"),
    ("interaction_annotation.json", "Взаимодействие"),
    ("vip_benefits_annotation.json", "VIP Benefits"),
    ("compliance_annotation.json", "Compliance"),
)


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _calls_from_artifact(output_dir: Path) -> Iterable[tuple[str, dict[str, Any]]]:
    """Yield only calls underpinning the current final artifacts."""
    for name, role in TEXT_ARTIFACTS:
        artifact = read_json(output_dir / name)
        for call in artifact.get("calls") or []:
            if isinstance(call, dict):
                yield role, call

    events = read_json(output_dir / "setups_deliveries.json")
    root = output_dir / "ai" / "deepseek_events"
    for prefix, version, event_key, role in (
        ("S", DS_SETUP_PROMPT_VERSION, "setups", "CTA · Setup"),
        ("D", DS_DELIVERY_PROMPT_VERSION, "deliveries", "CTA · Delivery"),
    ):
        for event in events.get(event_key) or []:
            event_id = str(event.get("id") or "")
            if not event_id.startswith(f"{prefix}_"):
                continue
            for path in sorted((root / version / event_id).glob("attempt_*/call.metadata.json")):
                value = read_json(path)
                if isinstance(value, dict):
                    yield role, value

    visual = read_json(output_dir / "providers" / "agy_gemini" / "visual_cta_analysis.json")
    for task in visual.get("tasks") or []:
        for attempt in task.get("attempts") or []:
            metadata = attempt.get("metadata")
            if isinstance(metadata, dict):
                yield "CTA · VLM", metadata

    brief_root = output_dir / "ai" / "manager_brief"
    if brief_root.is_dir():
        for path in sorted(brief_root.glob("*/brief.metadata.json")):
            value = read_json(path)
            if isinstance(value, dict) and not value.get("error"):
                yield "Telegram · Manager brief", value

    coach_path = output_dir / "coach_report.json"
    if coach_path.is_file():
        coach = read_json(coach_path)
        mode = str(coach.get("generation_mode") or "")
        if mode == "agy":
            metadata = (coach.get("agy") or {}).get("metadata")
            if isinstance(metadata, dict) and not metadata.get("error"):
                yield "Telegram · Streamer coach", metadata
        elif mode == "deepseek_fallback":
            values = (coach.get("deepseek") or {}).get("metadata") or []
            if isinstance(values, list) and values and isinstance(values[-1], dict):
                yield "Telegram · Streamer coach", values[-1]


def build_model_usage(output_dir: Path, transcript_id: str) -> dict[str, Any]:
    """Write a model-level usage summary that does not invent quota percentages."""
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for role, metadata in _calls_from_artifact(output_dir):
        provider = str(metadata.get("provider") or "unknown")
        model = str(metadata.get("model") or "unknown")
        effort = str(metadata.get("reasoning_effort") or metadata.get("effort") or "—")
        usage = metadata.get("usage") if isinstance(metadata.get("usage"), dict) else {}
        key = (provider, model, effort)
        item = groups.setdefault(key, {"provider": provider, "model": model, "reasoning_effort": effort, "roles": set(), "requests": 0, "input_tokens": 0.0, "output_tokens": 0.0, "thinking_tokens": 0.0, "cache_read_tokens": 0.0, "total_tokens": 0.0, "cost_rub": 0.0, "cost_known": False})
        item["roles"].add(role)
        item["requests"] += 1
        item["input_tokens"] += _number(usage.get("input_tokens", usage.get("prompt_tokens")))
        item["output_tokens"] += _number(usage.get("output_tokens", usage.get("completion_tokens")))
        item["thinking_tokens"] += _number(usage.get("thinking_tokens"))
        item["cache_read_tokens"] += _number(usage.get("cache_read_tokens"))
        item["total_tokens"] += _number(usage.get("total_tokens"))
        if usage.get("cost_request") is not None:
            item["cost_rub"] += _number(usage.get("cost_request"))
            item["cost_known"] = True

    rows = [{
        "provider": item["provider"], "model": item["model"], "reasoning_effort": item["reasoning_effort"], "roles": sorted(item["roles"]), "requests": int(item["requests"]),
        "input_tokens": int(round(item["input_tokens"])), "output_tokens": int(round(item["output_tokens"])), "thinking_tokens": int(round(item["thinking_tokens"])), "cache_read_tokens": int(round(item["cache_read_tokens"])),
        "total_tokens": int(round(item["total_tokens"])), "quota_tokens": int(round(item["total_tokens"])), "cost_rub": round(item["cost_rub"], 4) if item["cost_known"] else None,
    } for item in groups.values()]
    rows.sort(key=lambda row: (row["provider"], row["model"], row["reasoning_effort"]))
    if not rows:
        raise PipelineError("No successful model-call usage was found for the report")
    result = {"version": "model-usage-2026-08-30.1", "transcript_id": transcript_id, "quota_definition": "provider-reported total_tokens; remaining quota percentage is not exposed by provider APIs", "rows": rows, "total_cost_rub": round(sum(float(row["cost_rub"] or 0) for row in rows), 4)}
    write_json(output_dir / "model_usage.json", result)
    return result
