from __future__ import annotations

import html
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
import unicodedata

from .config import streamer_name

from .core import PipelineError, format_time, read_json, write_json
from .manager_brief import MANAGER_BRIEF_PROMPT_VERSION, create_manager_brief
from .vip_benefit_taxonomy import VIP_BENEFITS, canonicalize_vip_benefits


INTERACTION_LABELS = {
    "chat_reference": "ОТВЕТЫ",
    "chat_request": "ВОПРОСЫ",
    "greeting": "ПРИВЕТСТВ.",
    "call_to_subscription": "ПОДПИСКА",
    "call_to_like": "ЛАЙК",
    "individual_invite": "ЛИЧН.ПРИГЛ.",
}
SETUP_SHORT = {
    "profit_success": "РЕЗУЛЬТАТ",
    "audience_question": "ВОПР",
    "community_motivation": "КОМЬЮН.",
    "bot_generator": "БОТ",
    "education_strategy": "ОБУЧЕНИЕ",
    "giveaway_contest": "КОНКУРС",
    "uncategorized": "БЕЗ КАТ.",
}
SETUP_LEGEND = {
    "profit_success": "плюс / результат",
    "audience_question": "вопрос аудитории",
    "community_motivation": "комьюнити",
    "bot_generator": "бот / сигналы",
    "education_strategy": "обучение",
    "giveaway_contest": "конкурс / розыгрыш",
    "uncategorized": "без категории",
}

# The order is intentionally stable: every missing-CTA row becomes a compact
# four-column grid after its linked timecode.  Labels are right-aligned in a
# three-character slot so two-character Russian abbreviations do not make the
# later columns drift.
CTA_ROUTE_COLUMNS = ("ПР", "VIP", "ТГ", "Д")
CRITICAL_COMPLIANCE_TOPICS = {
    "money_result_amount",
    "other_messenger",
    "other_platform",
}


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    value = max(0, int(round(seconds)))
    return f"{value // 3600}:{(value % 3600) // 60:02d}:{value % 60:02d}" if value >= 3600 else f"{value // 60:02d}:{value % 60:02d}"


def _average_gap(rows: list[dict[str, Any]], utterances: dict[str, dict[str, Any]]) -> float | None:
    selected = sorted((utterances[row["id"]] for row in rows), key=lambda row: (float(row["start"]), float(row["end"])))
    if len(selected) < 2:
        return None
    gaps = [max(0.0, float(b["start"]) - float(a["end"])) for a, b in zip(selected, selected[1:])]
    return sum(gaps) / len(gaps)


def _audience_contact_cadence(
    rows: list[dict[str, Any]],
    utterances: dict[str, dict[str, Any]],
    duration_seconds: float,
) -> dict[str, Any]:
    """Measure the longest silence between greeting/answer/question events.

    Averages hide long unattended stretches.  The manager requirement is an
    actual cadence, so include the opening and closing intervals and mark the
    KPI green only when every interval is two minutes or shorter.
    """
    ids = {str(row["id"]) for row in rows}
    selected = sorted(
        (utterances[row_id] for row_id in ids if row_id in utterances),
        key=lambda row: (float(row["start"]), float(row["end"])),
    )
    if not selected:
        return {"count": 0, "max_gap_seconds": None, "meets_two_minute_cadence": False}
    gaps = [max(0.0, float(selected[0]["start"]))]
    gaps.extend(max(0.0, float(right["start"]) - float(left["end"])) for left, right in zip(selected, selected[1:]))
    gaps.append(max(0.0, duration_seconds - float(selected[-1]["end"])))
    max_gap = max(gaps)
    return {
        "count": len(selected),
        "max_gap_seconds": max_gap,
        "meets_two_minute_cadence": max_gap <= 120,
    }


def _rate(count: int, duration_minutes: float) -> float:
    return count / (duration_minutes / 60.0) if duration_minutes > 0 else 0.0


def _display_width(value: str) -> int:
    """Return a conservative monospace width for the ASCII-framed KPI box."""
    width = 0
    for character in value:
        if unicodedata.category(character) == "So":
            raise PipelineError("Manager report KPI frame must not contain emoji or symbol glyphs")
        if not unicodedata.combining(character):
            width += 2 if unicodedata.east_asian_width(character) in {"F", "W"} else 1
    return width


def _frame(label: str, rows: list[tuple[str, str]]) -> str:
    width = 20
    if _display_width(label) + 1 > width:
        raise PipelineError(f"Manager report frame label is too long: {label}")
    # Telegram Android may render Unicode box-drawing characters through a
    # proportional fallback font even inside <pre>. ASCII frame characters
    # stay in the primary monospace font on both desktop and mobile clients.
    lines = ["+" + "-" * width + "+", "|" + (" " + label).ljust(width) + "|", "+" + "-" * width + "+"]
    for key, value in rows:
        available = width - 1
        if _display_width(key) + _display_width(value) > available:
            raise PipelineError(f"Manager report KPI does not fit 22 characters: {key}={value}")
        content = " " + key + " " * (available - _display_width(key) - _display_width(value)) + value
        lines.append("|" + content + "|")
    lines.append("+" + "-" * width + "+")
    if any(_display_width(line) != 22 for line in lines):
        raise PipelineError("Manager report frame width invariant failed")
    return "\n".join(lines)


MISSING_STAGE_LABELS = {
    "ПР": "профиль",
    "VIP": "ссылка на VIP",
    "ТГ": "Telegram",
    "Д": "действие в Telegram",
}


def _format_duration(duration_minutes: float) -> str:
    total_seconds = int(round(duration_minutes * 60))
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    if hours > 0:
        return f"{hours} ч {minutes:02d} мин" if minutes else f"{hours} ч"
    return f"{minutes} мин"


def _format_missing_group_name(missing_codes: tuple[str, ...]) -> str:
    ordered = [MISSING_STAGE_LABELS[code] for code in CTA_ROUTE_COLUMNS if code in missing_codes]
    if not ordered:
        return "неизвестный этап"
    if len(ordered) == 1:
        return ordered[0]
    if len(ordered) == 2:
        return f"{ordered[0]} и {ordered[1]}"
    return f"{', '.join(ordered[:-1])} и {ordered[-1]}"


def _two_column_header(label: str, value_label: str) -> str:
    return f"{label:<15}{value_label:>5}"


def _table(header: str, columns: str, rows: Iterable[tuple[str, int] | tuple[str, int, str]]) -> str:
    lines = [header, columns]
    for row in rows:
        if len(row) == 2:
            label, count = row
            lines.append(f"{label:<15}{count:>5}")
        else:
            label, count, value = row
            lines.append(f"{label:<12}{count:>3}{value:>6}")
    if any(len(line) > 22 for line in lines):
        raise PipelineError(f"Manager report table {header} exceeds 22 characters")
    return "\n".join(lines)


def _normalize_entity(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def collect_significant_row_ids(
    *,
    cta_rows: Iterable[dict[str, Any]],
    negative_rows: Iterable[dict[str, Any]],
    interaction_rows: Iterable[dict[str, Any]],
    benefit_rows: Iterable[dict[str, Any]],
    compliance_rows: Iterable[dict[str, Any]],
    events: dict[str, Any],
    visual: dict[str, Any],
) -> set[str]:
    """Return rows that carry a model or VLM result, excluding translation-only rows."""
    significant: set[str] = set()
    for row in cta_rows:
        if int(row.get("cta_setup") or 0) == 1 or str(row.get("cta_delivery") or "") in {"Да", "Частично"}:
            significant.add(str(row.get("id") or ""))
    for row in negative_rows:
        if int(row.get("is_negative") or 0) == 1:
            significant.add(str(row.get("id") or ""))
    for row in interaction_rows:
        if any(value != "none" for value in (row.get("interaction_types") or [])):
            significant.add(str(row.get("id") or ""))
    for row in benefit_rows:
        if row.get("vip_benefits"):
            significant.add(str(row.get("id") or ""))
    for row in compliance_rows:
        if row.get("topics") or row.get("entities"):
            significant.add(str(row.get("id") or ""))
    for event_kind in ("setups", "deliveries"):
        for event in events.get(event_kind) or []:
            significant.update(str(row_id) for row_id in (event.get("rows") or []) if row_id)
            evidence = event.get("setup_evidence") or event.get("delivery_evidence") or {}
            if evidence.get("row_id"):
                significant.add(str(evidence["row_id"]))
    for task in visual.get("tasks") or []:
        if task.get("row_id"):
            significant.add(str(task["row_id"]))
        for mention in task.get("source_mentions") or []:
            if mention.get("row_id"):
                significant.add(str(mention["row_id"]))
    significant.discard("")
    return significant


def _missing_route_columns(missing: Iterable[str]) -> str:
    """Render the fixed-width missing CTA-route columns for Telegram HTML."""
    values = set(missing)
    unknown = values - set(CTA_ROUTE_COLUMNS)
    if unknown:
        raise PipelineError(f"Unknown CTA route columns: {sorted(unknown)}")
    return " ".join(label.rjust(3) if label in values else " " * 3 for label in CTA_ROUTE_COLUMNS)


def _details(summary: str, body: str, *, pre: bool = True, html_body: bool = False) -> str:
    escaped = body if html_body else html.escape(body)
    if pre:
        content = f"<pre>{escaped}</pre>"
    elif html_body and any(token in escaped for token in ("<p>", "<blockquote>", "<div>", "<pre>")):
        content = escaped
    else:
        content = f"<p>{escaped.replace(chr(10), '<br>')}</p>"
    return f"<details><summary>{html.escape(summary)}</summary>{content}</details>"


def _compose_rich_html(header: str, brief: str, attention: str, sections: list[str]) -> str:
    """Keep metadata first, then the manager brief, then the detailed report."""
    # Rich Message HTML collapses literal newlines in text nodes. The brief is
    # already sanitized Telegram HTML, so preserve its paragraph boundaries
    # with explicit line-break elements before embedding it in the document.
    brief_html = str(brief).replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    return "".join([
        header,
        brief_html,
        "\n\n",
        f"<pre>{html.escape(attention)}</pre>",
        *sections,
    ])


def _drive_created_time(source: dict[str, Any]) -> str:
    raw = str(source.get("drive_created_at") or source.get("created_time") or "").strip()
    if not raw:
        return "—"
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return value.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M МСК")
    except ValueError:
        return raw


def build_manager_report(output_dir: Path, source: dict[str, Any]) -> dict[str, Any]:
    transcript = read_json(output_dir / "transcript.json")
    metrics = read_json(output_dir / "stream_metrics.json")
    events = read_json(output_dir / "setups_deliveries.json")
    cta = read_json(output_dir / "cta_annotation.json")
    negative = read_json(output_dir / "negative_annotation.json")
    interaction = read_json(output_dir / "interaction_annotation.json")
    benefits = read_json(output_dir / "vip_benefits_annotation.json")
    compliance = read_json(output_dir / "compliance_annotation.json")
    translation = read_json(output_dir / "translation.json")
    visual = read_json(output_dir / "providers" / "agy_gemini" / "visual_cta_analysis.json")
    proof_path = output_dir / "delivery_screenshot_proof.json"
    proof = read_json(proof_path) if proof_path.exists() else {"deliveries": []}
    sheet_manifest = read_json(output_dir / "google_sheet_manifest.json")
    sheet_links = sheet_manifest.get("row_links") or {}
    utterances = {row["id"]: row for row in transcript["utterances"]}
    translations = {
        str(row.get("id") or ""): str(row.get("translation_ru") or "")
        for row in translation.get("rows") or []
    }
    duration = float(transcript.get("duration") or 0)

    negative_rows = [row for row in negative["rows"] if int(row.get("is_negative") or 0) == 1]
    negative_times = [_clock(float(utterances[row["id"]]["start"])) for row in negative_rows]
    negative_gap = _average_gap(negative_rows, utterances)

    setup_by_id = {event["id"]: event for event in events.get("setups") or []}
    uncovered = [row for row in metrics.get("setup_audit", []) if row.get("status") == "uncovered"]
    missed = [{
        "setup_id": row["setup_id"], "time": _clock(float(row["start_seconds"])),
        "row_id": str((setup_by_id.get(row["setup_id"], {}).get("rows") or [""])[0]),
        "categories": row.get("categories") or ["uncategorized"],
        "label": "+".join(SETUP_SHORT.get(tag, tag.upper()) for tag in (row.get("categories") or ["uncategorized"])),
        "quote_es": str((setup_by_id.get(row["setup_id"], {}).get("setup_evidence") or {}).get("quote_es") or ""),
        "quote_ru": str((setup_by_id.get(row["setup_id"], {}).get("setup_evidence") or {}).get("quote_ru") or ""),
    } for row in uncovered]

    proof_by_id = {row["delivery_id"]: row for row in proof.get("deliveries") or []}
    delivery_rows = []
    for event in events.get("deliveries", []):
        route = set(event.get("route") or [])
        missing = []
        if not {"tiktok_profile", "profile_link"} <= route:
            missing.append("ПР")
        if "vip_access" not in route:
            missing.append("VIP")
        if "telegram_destination" not in route:
            missing.append("ТГ")
        if "required_action" not in route:
            missing.append("Д")
        first = utterances[event["rows"][0]]
        delivery_rows.append({"delivery_id": event["id"], "time": _clock(float(first["start"])), "row_id": first["id"], "missing": missing,
                              "verdict": event.get("verdict") or "", "screenshot_proof": (proof_by_id.get(event["id"]) or {}).get("status") or "Не подтверждено"})

    significant_ids = collect_significant_row_ids(
        cta_rows=cta["rows"],
        negative_rows=negative["rows"],
        interaction_rows=interaction["rows"],
        benefit_rows=benefits["rows"],
        compliance_rows=compliance["rows"],
        events=events,
        visual=visual,
    )
    unknown_significant = sorted(significant_ids - set(utterances))
    if unknown_significant:
        raise PipelineError(f"Significant analysis rows are absent from transcript: {unknown_significant}")
    missing_significant_links = sorted(
        row_id for row_id in significant_ids
        if not str((sheet_links.get(row_id) or {}).get("url") or "")
    )
    if missing_significant_links:
        raise PipelineError(f"Significant analysis rows are absent from Google Sheet links: {missing_significant_links}")
    time_urls: dict[str, str] = {}
    for row in transcript["utterances"]:
        row_id = str(row["id"])
        if row_id not in significant_ids:
            continue
        label = f"[{_clock(float(row['start']))}]"
        # Several adjacent utterances can share a rounded second. Keep the
        # first transcript row so the URL is deterministic.
        time_urls.setdefault(label, str(sheet_links[row_id]["url"]))

    entities_by_key: dict[str, dict[str, Any]] = {}
    critical_compliance_evidence: list[dict[str, Any]] = []
    for row in compliance["rows"]:
        row_id = str(row.get("id") or "")
        if row_id not in utterances:
            raise PipelineError(f"Compliance row is absent from transcript: {row_id}")
        topics = [str(item) for item in (row.get("topics") or [])]
        entities = [str(item).strip() for item in (row.get("entities") or []) if str(item).strip()]
        for entity in entities:
            key = _normalize_entity(entity)
            item = entities_by_key.setdefault(key, {
                "entity": entity,
                "row_ids": [],
                "times": [],
                "first_start": float(utterances[row_id]["start"]),
            })
            if row_id not in item["row_ids"]:
                item["row_ids"].append(row_id)
                item["times"].append({
                    "time": _clock(float(utterances[row_id]["start"])),
                    "row_id": row_id,
                })
        if set(topics) & CRITICAL_COMPLIANCE_TOPICS:
            translated = translations.get(row_id, "").strip()
            if not translated:
                raise PipelineError(f"Critical compliance row has no Russian translation: {row_id}")
            critical_compliance_evidence.append({
                "row_id": row_id,
                "time": _clock(float(utterances[row_id]["start"])),
                "url": str(sheet_links[row_id]["url"]),
                "topics": topics,
                "entities": entities,
                "translation_ru": translated,
            })
    stop_words = sorted(
        (
            {
                "entity": item["entity"],
                "count": len(item["row_ids"]),
                "row_ids": item["row_ids"],
                "times": item["times"],
            }
            for item in entities_by_key.values()
        ),
        key=lambda item: min(float(utterances[row_id]["start"]) for row_id in item["row_ids"]),
    )
    critical_compliance_evidence.sort(key=lambda item: float(utterances[item["row_id"]]["start"]))

    def link_time(row_id: str, label: str) -> str:
        target = str((sheet_links.get(row_id) or {}).get("url") or "")
        if not target:
            return html.escape(label)
        return f'<a href="{html.escape(target, quote=True)}">{html.escape(label)}</a>'

    benefit_counts: Counter[str] = Counter()
    for row in benefits["rows"]:
        # Canonicalization also migrates historical output. Unknown aliases
        # raise PipelineError here instead of silently disappearing as zeroes.
        benefit_counts.update(canonicalize_vip_benefits(row.get("vip_benefits") or []))
    interaction_groups: dict[str, list[dict[str, Any]]] = {tag: [] for tag in INTERACTION_LABELS}
    for row in interaction["rows"]:
        for tag in row.get("interaction_types") or []:
            if tag in interaction_groups:
                interaction_groups[tag].append(row)
    contact_rows = [
        row
        for tag in ("greeting", "chat_reference", "chat_request")
        for row in interaction_groups[tag]
    ]
    audience_contact = _audience_contact_cadence(contact_rows, utterances, duration * 60)

    data = {
        "version": "manager-report-2026-09-03.2",
        "transcript_id": transcript["transcript_id"],
        "duration_minutes": duration,
        "source": source,
        "fireflies_url": transcript.get("url") or "",
        "google_sheet_url": str(sheet_manifest.get("spreadsheet_url") or ""),
        "kpi": {
            "setup_total": int(metrics["setup"]["total"]),
            "setup_uncovered": int(metrics["utilization"]["uncovered"]),
            "setup_average_gap_seconds": metrics["setup"].get("average_gap_seconds"),
            "delivery_total": int(metrics["delivery"]["total"]),
            "delivery_full": int(metrics["delivery"]["full"]),
            "delivery_visual_confirmed": sum(row["screenshot_proof"] in {"Полностью подтверждено", "Частично подтверждено"} for row in delivery_rows),
            "delivery_average_gap_seconds": metrics["delivery"].get("average_gap_seconds"),
            "negative_count": len(negative_rows),
            "negative_average_gap_seconds": negative_gap,
            "negative_per_hour": _rate(len(negative_rows), duration),
            "audience_contact": audience_contact,
        },
        "missed_setups": missed,
        "deliveries": delivery_rows,
        "negative_times": negative_times,
        "negative": [{"time": _clock(float(utterances[row["id"]]["start"])), "row_id": row["id"], "quote_ru": str(row.get("negative_quote_ru") or "")} for row in negative_rows],
        "vip_benefits": [{"id": item.id, "label": item.report_label_ru, "count": benefit_counts[item.id], "per_hour": _rate(benefit_counts[item.id], duration)} for item in VIP_BENEFITS],
        "interaction": [{
            "id": tag, "label": label, "count": len(interaction_groups[tag]),
            "average_gap_seconds": _average_gap(interaction_groups[tag], utterances),
        } for tag, label in INTERACTION_LABELS.items()],
        "significant_row_ids": sorted(significant_ids),
        "stop_words": stop_words,
        "critical_compliance_evidence": critical_compliance_evidence,
    }
    kpi = data["kpi"]
    attention = _frame("ГЛАВНОЕ", [
        ("SETUP УПУЩ.", f"{kpi['setup_uncovered']} / {kpi['setup_total']}"),
        ("CTA ПОЛН.", f"{kpi['delivery_full']} / {kpi['delivery_total']}"),
        ("CTA. ВИЗ.", f"{kpi['delivery_visual_confirmed']} / {kpi['delivery_total']}"),
        ("SETUP СР.", _clock(kpi["setup_average_gap_seconds"])),
        ("CTA СР.", _clock(kpi["delivery_average_gap_seconds"])),
        ("НЕГАТИВ", f"{kpi['negative_count']} СОБ"),
        ("НЕГАТИВ СР.", _clock(kpi["negative_average_gap_seconds"])),
        ("ЧАТ МАКС.", _clock(kpi["audience_contact"]["max_gap_seconds"])),
    ])
    missed_rows_html = "<br>".join(
        f"{link_time(row['row_id'], row['time'])} <code>{html.escape(row['label'])}</code>"
        + (":" if row["quote_ru"] else "")
        + (f"<blockquote>{html.escape(row['quote_ru'])}</blockquote>" if row["quote_ru"] else "")
        for row in missed
    ) or "Нет"
    used_categories = list(dict.fromkeys(tag for row in missed for tag in row["categories"]))
    legend_html = "<br>".join(
        f"<code>{html.escape(SETUP_SHORT.get(tag, tag.upper()))}</code> — {html.escape(SETUP_LEGEND.get(tag, tag))}"
        for tag in used_categories
    ) or "Не требуется"
    missed_html = f"<p>{missed_rows_html}</p><p>────────────────────<br><b>ЛЕГЕНДА</b><br>{legend_html}</p>"

    missed_cta_groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    total_missed_cta = 0
    for row in delivery_rows:
        if row["missing"]:
            total_missed_cta += 1
            key = tuple(code for code in CTA_ROUTE_COLUMNS if code in row["missing"])
            missed_cta_groups.setdefault(key, []).append(row)

    if missed_cta_groups:
        group_lines = []
        for key, rows in sorted(missed_cta_groups.items(), key=lambda item: len(item[1]), reverse=True):
            links = ", ".join(link_time(r["row_id"], r["time"]) for r in rows)
            stage_name = _format_missing_group_name(key)
            group_lines.append(f"• Пропущено: {html.escape(stage_name)} — {len(rows)}: {links}")
        cta_rows_html = "<br>".join(group_lines)
    else:
        cta_rows_html = "Нет"

    cta_html = f"<p>{cta_rows_html}</p>"

    negative_legend = (
        "────────────────────<br><b>ЛЕГЕНДА</b><br>"
        "Фиксируются эмоциональные срывы, раздражение, споры со зрителями или негативные оценки рынка"
    )
    negative_items = "<br>".join(
        f"{link_time(row['row_id'], row['time'])}:<blockquote>{html.escape(row['quote_ru'])}</blockquote>" if row["quote_ru"] else link_time(row["row_id"], row["time"])
        for row in data["negative"]
    ) or "Нет"
    negative_body = f"<p>{negative_items}</p><p>{negative_legend}</p>"

    delivery_label = {"Полный": "ПОЛН", "Частичный": "ЧАСТ"}
    proof_label = {"Полностью подтверждено": "ВИЗ+", "Частично подтверждено": "ВИЗ±", "Не подтверждено": "ВИЗ−"}
    delivery_body = "<br>".join(
        f"{link_time(row['row_id'], row['time'])} · <code>{delivery_label.get(row['verdict'], row['verdict'])} · {proof_label.get(row['screenshot_proof'], row['screenshot_proof'])}</code>" for row in delivery_rows
    ) or "Нет"
    delivery_body += (
        "<br>────────────────────<br><b>ЛЕГЕНДА</b><br>"
        "<code>ПОЛН/ЧАСТ</code> — полнота CTA (пройдены все этапы маршрута / часть этапов пропущена)<br>"
        "<code>ВИЗ+</code> — полное, <code>ВИЗ±</code> — частичное, <code>ВИЗ−</code> — нет визуального подтверждения"
    )

    benefits_table = _table("БЕНЕФИТЫ VIP", _two_column_header("ТИП", "N"), [
        (row["label"], row["count"]) for row in data["vip_benefits"]
    ])
    benefits_legend = (
        "────────────────────<br><b>ЛЕГЕНДА</b><br>"
        "<code>N</code> — количество зафиксированных упоминаний"
    )
    benefits_body = f"<pre>{html.escape(benefits_table)}</pre><p>{benefits_legend}</p>"

    interaction_table = _table("ВЗАИМОДЕЙСТВИЕ", _two_column_header("ТИП", "N"), [
        (row["label"], row["count"]) for row in data["interaction"]
    ])
    interaction_legend = (
        "────────────────────<br><b>ЛЕГЕНДА</b><br>"
        "<code>N</code> — количество зафиксированных взаимодействий<br>"
        "Макс. пауза чата — приветствия, ответы и вопросы суммарно; "
        f"максимальный промежуток: <b>{'соответствует норме' if audience_contact['meets_two_minute_cadence'] else 'нарушает норму'}, "
        f"{html.escape(_clock(audience_contact['max_gap_seconds']))}</b>"
    )
    interaction_body = f"<pre>{html.escape(interaction_table)}</pre><p>{interaction_legend}</p>"

    if stop_words:
        stop_lines = []
        for item in stop_words:
            links = ", ".join(link_time(time["row_id"], time["time"]) for time in item["times"])
            stop_lines.append(f"• {html.escape(item['entity'])} — {item['count']}: {links}")
        stop_words_body = f"<p>{'<br>'.join(stop_lines)}</p>"
    else:
        stop_words_body = "<p>Нарушений нет.</p>"

    drive_url = str(source.get("drive_file_url") or source.get("google_drive_url") or "")
    duration_str = _format_duration(duration)
    header = (
        f"<h3>ОТЧЁТ ПО СТРИМУ</h3><p><b>Стример:</b> {html.escape(streamer_name(source))}<br>"
        f"<b>Файл:</b> {html.escape(str(source.get('file_name') or '—'))}<br>"
        f"<b>Длительность:</b> {html.escape(duration_str)}<br>"
        f"<b>Загружено:</b> {html.escape(_drive_created_time(source))}<br>"
        f"<a href=\"{html.escape(drive_url, quote=True)}\">Открыть видео</a> · "
        f"<a href=\"{html.escape(str(data['fireflies_url']), quote=True)}\">Открыть Fireflies</a> · "
        f"<a href=\"{html.escape(str(sheet_manifest.get('spreadsheet_url') or ''), quote=True)}\">Открыть таблицу</a></p>"
    )
    report_sections = [
        f"<details><summary>УПУЩЕННЫЕ SETUP · {len(missed)}</summary>{missed_html}</details>",
        _details(f"CTA · ПРОПУЩЕННЫЕ ЭТАПЫ · {total_missed_cta}", cta_html, pre=False, html_body=True),
        _details("ДЕМОНСТРАЦИЯ CTA", delivery_body, pre=False, html_body=True),
        _details("НЕГАТИВ", negative_body, pre=False, html_body=True),
        _details("БЕНЕФИТЫ VIP", benefits_body, pre=False, html_body=True),
        _details("ВЗАИМОДЕЙСТВИЕ", interaction_body, pre=False, html_body=True),
        _details(f"СТОП-СЛОВА · {len(stop_words)}", stop_words_body, pre=False, html_body=True),
    ]
    report_body_html = "".join([header, f"<pre>{html.escape(attention)}</pre>", *report_sections])
    brief, brief_metadata = create_manager_brief(
        output_dir=output_dir,
        current_post=report_body_html,
        kpi=kpi,
        time_urls=time_urls,
        compliance_evidence=critical_compliance_evidence,
    )
    rich_html = _compose_rich_html(header, brief, attention, report_sections)
    data["manager_brief"] = {
        "prompt_version": MANAGER_BRIEF_PROMPT_VERSION,
        "html": brief,
        "metadata": brief_metadata,
    }
    data["rich_html"] = rich_html
    write_json(output_dir / "manager_report.json", data)
    (output_dir / "manager_report.html").write_text(rich_html, encoding="utf-8")
    return data
