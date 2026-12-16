from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from .core import PipelineError, Transcript, format_time


METRICS_VERSION = "cta-metrics-2026-08-22.1"
DIRECT_DELIVERY_GRACE_SECONDS = 60
DELIVERY_COOLDOWN_SECONDS = 240
CATEGORY_LABELS = {
    "audience_question": "Вопрос аудитории",
    "profit_success": "Положительный результат",
    "giveaway_contest": "Конкурс / розыгрыш",
    "community_motivation": "Мотивация комьюнити",
    "education_strategy": "Обучение / стратегия",
    "bot_generator": "Бот / генератор",
    "uncategorized": "Без категории",
}


@dataclass(frozen=True)
class EventRange:
    id: str
    start: float
    end: float
    categories: tuple[str, ...] = ()
    verdict: str = ""


def _ranges(transcript: Transcript, events: list[dict[str, Any]], *, kind: str) -> list[EventRange]:
    by_id = {row.id: row for row in transcript.utterances}
    result: list[EventRange] = []
    seen: set[str] = set()
    for event in events:
        event_id = str(event.get("id") or "")
        row_ids = event.get("rows")
        if not event_id or event_id in seen or not isinstance(row_ids, list) or not row_ids:
            raise PipelineError(f"Invalid {kind} event in metrics input")
        seen.add(event_id)
        try:
            rows = [by_id[str(row_id)] for row_id in row_ids]
        except KeyError as exc:
            raise PipelineError(f"{kind} event {event_id} contains unknown Row ID {exc.args[0]}") from exc
        if any(next_row.index < row.index for row, next_row in zip(rows, rows[1:])):
            raise PipelineError(f"{kind} event {event_id} rows are out of transcript order")
        categories = tuple(dict.fromkeys(str(tag) for tag in (event.get("tags") or []) if str(tag)))
        if kind == "setup" and not set(categories) <= set(CATEGORY_LABELS) - {"uncategorized"}:
            raise PipelineError(f"Setup event {event_id} contains unsupported category")
        verdict = str(event.get("verdict") or "")
        if kind == "delivery" and verdict not in {"Полный", "Частичный"}:
            raise PipelineError(f"Delivery event {event_id} has invalid verdict")
        result.append(EventRange(event_id, rows[0].start, rows[-1].end, categories, verdict))
    return sorted(result, key=lambda event: (event.start, event.end, event.id))


def _average_gap_seconds(events: list[EventRange]) -> float | None:
    if len(events) < 2:
        return None
    gaps = [max(0.0, next_event.start - event.end) for event, next_event in zip(events, events[1:])]
    return sum(gaps) / len(gaps)


def _event_time(event: EventRange) -> dict[str, Any]:
    return {
        "start_seconds": round(event.start, 3),
        "end_seconds": round(event.end, 3),
        "start_time": format_time(event.start),
        "end_time": format_time(event.end),
    }


def compute_stream_metrics(transcript: Transcript, events: dict[str, Any]) -> dict[str, Any]:
    """Compute CTA metrics deterministically from already selected event ranges."""
    if events.get("transcript_id") != transcript.transcript_id:
        raise PipelineError("CTA events transcript ID does not match metrics transcript")
    setups = _ranges(transcript, list(events.get("setups") or []), kind="setup")
    deliveries = _ranges(transcript, list(events.get("deliveries") or []), kind="delivery")

    category_counts: Counter[str] = Counter()
    for setup in setups:
        category_counts.update(setup.categories or ("uncategorized",))
    category_rows = [
        {"id": category, "label": CATEGORY_LABELS[category], "count": category_counts.get(category, 0)}
        for category in CATEGORY_LABELS
        if category != "uncategorized" or category_counts.get(category, 0)
    ]

    audit: list[dict[str, Any]] = []
    utilization = Counter()
    uncovered_categories: Counter[str] = Counter()
    for setup in setups:
        direct = [
            delivery.id for delivery in deliveries
            if delivery.start <= setup.end + DIRECT_DELIVERY_GRACE_SECONDS and delivery.end >= setup.start
        ]
        if direct:
            status = "covered_direct"
            cooldown: list[str] = []
        else:
            # A cooldown can only come from a prior delivery. Its window is
            # [delivery.end, delivery.end + 240]; any overlap is sufficient.
            cooldown = [
                delivery.id for delivery in deliveries
                if delivery.end <= setup.start and delivery.end + DELIVERY_COOLDOWN_SECONDS >= setup.start
            ]
            status = "forgiven_cooldown" if cooldown else "uncovered"
        utilization[status] += 1
        categories = list(setup.categories or ("uncategorized",))
        if status == "uncovered":
            uncovered_categories.update(categories)
        audit.append({
            "setup_id": setup.id,
            **_event_time(setup),
            "categories": categories,
            "category_labels": [CATEGORY_LABELS[category] for category in categories],
            "status": status,
            "direct_delivery_ids": direct,
            "cooldown_delivery_ids": cooldown,
        })

    delivery_counts = Counter(delivery.verdict for delivery in deliveries)
    return {
        "version": METRICS_VERSION,
        "transcript_id": transcript.transcript_id,
        "rules": {
            "direct_delivery_grace_seconds": DIRECT_DELIVERY_GRACE_SECONDS,
            "delivery_cooldown_seconds": DELIVERY_COOLDOWN_SECONDS,
            "interval_definition": "max(0, next.start - current.end)",
            "direct_match": "delivery interval intersects [setup.start, setup.end + 60] inclusively",
            "cooldown_match": "prior delivery cooldown interval intersects setup interval inclusively",
        },
        "setup": {
            "total": len(setups),
            "average_gap_seconds": _average_gap_seconds(setups),
            "categories": category_rows,
        },
        "delivery": {
            "total": len(deliveries),
            "full": delivery_counts["Полный"],
            "partial": delivery_counts["Частичный"],
            "average_gap_seconds": _average_gap_seconds(deliveries),
        },
        "utilization": {
            "covered_direct": utilization["covered_direct"],
            "forgiven_cooldown": utilization["forgiven_cooldown"],
            "uncovered": utilization["uncovered"],
            "uncovered_categories": [
                {"id": category, "label": CATEGORY_LABELS[category], "count": uncovered_categories[category]}
                for category in CATEGORY_LABELS if uncovered_categories[category]
            ],
        },
        "setup_audit": audit,
    }
