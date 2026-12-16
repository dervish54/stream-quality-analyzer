"""Deterministic delivery screenshot proof from AGY VLM facts."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .core import PipelineError, read_json, write_json

ELIGIBLE = {
    "tiktok_profile", "link_hub", "community_page", "telegram_bot", "signal_bot",
    "open_in_browser_instruction",
}


def compute_delivery_screenshot_proof(output_dir: Path, transcript_id: str) -> dict[str, Any]:
    events = read_json(output_dir / "setups_deliveries.json")
    visual = read_json(output_dir / "providers" / "agy_gemini" / "visual_cta_analysis.json")
    if visual.get("transcript_id") != transcript_id:
        raise PipelineError("AGY VLM artifact does not match transcript for screenshot proof")
    by_delivery: dict[str, set[str]] = {}
    for item in visual.get("deliveries") or []:
        observed = {str(value) for value in item.get("visual_elements") or []}
        by_delivery[str(item.get("delivery_id"))] = observed & ELIGIBLE
    deliveries = []
    for event in events.get("deliveries") or []:
        elements = sorted(by_delivery.get(str(event.get("id")), set()))
        status = "Полностью подтверждено" if len(elements) >= 2 else "Частично подтверждено" if len(elements) == 1 else "Не подтверждено"
        deliveries.append({"delivery_id": event["id"], "visible_elements": elements, "count": len(elements), "status": status})
    result = {"transcript_id": transcript_id, "eligible_elements": sorted(ELIGIBLE), "deliveries": deliveries}
    write_json(output_dir / "delivery_screenshot_proof.json", result)
    return result
