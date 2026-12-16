"""Rebuild a manager report from an already published Stream Quality XLSX."""
from __future__ import annotations

import re
from collections import OrderedDict
from datetime import time as datetime_time, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .core import PipelineError, write_json
from .manager_report import collect_significant_row_ids, build_manager_report
from .report_builder_python import HEADERS


def _text(value: Any) -> str:
    return str(value or "").strip()


def _values(value: Any) -> list[str]:
    return [item.strip() for item in re.split(r"\s*(?:,|\|)\s*", _text(value)) if item.strip()]


def _truthy(value: Any) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "да", "истина"}


def _seconds(value: Any) -> float:
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, datetime_time):
        return value.hour * 3600 + value.minute * 60 + value.second + value.microsecond / 1_000_000
    match = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?)", _text(value))
    if match:
        parts = [int(item) for item in match.group(1).split(":")]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number * 86400 if 0 < number < 1 else number


def _number(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _row_text(value: str) -> tuple[str, str]:
    if ":" not in value:
        return "Streamer", value
    speaker, text = value.split(":", 1)
    if 0 < len(speaker) <= 80:
        return speaker.strip() or "Streamer", text.strip()
    return "Streamer", value


def _sheet_base_url(sheet_url: str) -> tuple[str, str]:
    parsed = urlsplit(sheet_url)
    query = parse_qs(parsed.query)
    fragment = parse_qs(parsed.fragment)
    gid = (fragment.get("gid") or query.get("gid") or ["0"])[0]
    base = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
    return base, gid


def _average_gap(starts: list[float]) -> float | None:
    if len(starts) < 2:
        return None
    ordered = sorted(starts)
    return sum(right - left for left, right in zip(ordered, ordered[1:])) / (len(ordered) - 1)


def _summary_value(summary: Any, row: int, column: int) -> Any:
    return summary.cell(row=row, column=column).value


def _uncovered(summary: Any) -> list[dict[str, Any]]:
    section_row = None
    for row in summary.iter_rows():
        if any(_text(cell.value) == "Неутилизированные setup" for cell in row):
            section_row = row[0].row
            break
    if section_row is None:
        return []
    result = []
    for row in summary.iter_rows(min_row=section_row + 2):
        values = [cell.value for cell in row[:5]]
        if _text(values[0]) in {"", "Расход моделей"}:
            break
        if _text(values[0]) == "—":
            continue
        result.append({
            "setup_id": _text(values[0]),
            "start_time": _text(values[1]),
            "end_time": _text(values[2]),
            "category_labels": _values(values[3]),
            "status": "uncovered",
            "start_seconds": _seconds(values[1]),
        })
    return result


def build_replay_artifacts(
    xlsx_path: Path,
    output_dir: Path,
    *,
    sheet_url: str,
    source: dict[str, Any],
    duration_minutes: float | None = None,
    transcript_id: str | None = None,
    fireflies_url: str | None = None,
) -> dict[str, Any]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise PipelineError("XLSX replay requires openpyxl") from exc

    if not xlsx_path.is_file():
        raise PipelineError(f"XLSX file does not exist: {xlsx_path}")
    workbook = load_workbook(xlsx_path, data_only=True, read_only=True)
    if "Транскрипт" not in workbook.sheetnames:
        raise PipelineError("XLSX replay requires a Транскрипт worksheet")
    transcript_sheet = workbook["Транскрипт"]
    summary = workbook["Итог"] if "Итог" in workbook.sheetnames else workbook.worksheets[0]
    headers = [_text(cell.value) for cell in next(transcript_sheet.iter_rows(min_row=1, max_row=1))]
    positions = {name: index for index, name in enumerate(headers)}
    missing = [name for name in HEADERS if name not in positions]
    if missing:
        raise PipelineError(f"XLSX replay is missing columns: {missing}")

    rows: list[dict[str, Any]] = []
    for excel_row, values in enumerate(transcript_sheet.iter_rows(min_row=2, values_only=True), start=2):
        row = list(values)
        row_id = _text(row[positions["Row ID"]] if positions["Row ID"] < len(row) else "")
        if not row_id:
            continue
        timestamp = _text(row[positions["Таймкод"]])
        start = _seconds(timestamp)
        end_match = re.search(r"-\s*(\d{1,2}:\d{2}(?::\d{2})?)", timestamp)
        end = _seconds(end_match.group(1)) if end_match else start + 1
        speaker, text = _row_text(_text(row[positions["Текст (ES)"]]))
        rows.append({
            "excel_row": excel_row,
            "id": row_id,
            "start": start,
            "end": max(start, end),
            "timestamp": timestamp,
            "speaker": speaker,
            "text": text,
            "translation": _text(row[positions["Перевод (RU)"]]),
            "cta_element": _values(row[positions["CTA Element"]]),
            "cta_quote": _text(row[positions["CTA Quote"]]),
            "negative": _truthy(row[positions["Negative"]]),
            "negative_quote": _text(row[positions["Negative Quote (РУ)"]]),
            "setup_id": _text(row[positions["Setup ID"]]),
            "setup_verdict": _text(row[positions["Setup Verdict"]]),
            "setup_quote": _text(row[positions["Setup Quote (ES)"]]),
            "delivery_id": _text(row[positions["DS Delivery ID"]]),
            "delivery_verdict": _text(row[positions["Delivery Verdict"]]),
            "proof": _text(row[positions["Screenshot Proof"]]),
            "route": _values(row[positions["Route Elements"]]),
            "interaction": _values(row[positions["Interaction"]]),
            "benefits": _values(row[positions["VIP Benefits"]]),
            "visual_first": _text(row[positions["VLM · Первый"]]),
            "visual_shifted": _text(row[positions["VLM · Второй"]]),
            "visual_delivery": _text(row[positions["VLM · Delivery"]]),
            "compliance_topics": _values(row[positions["Compliance Topics"]]),
            "compliance_entities": _values(row[positions["Compliance Entities"]]),
        })
    if not rows:
        raise PipelineError("XLSX replay contains no transcript rows")

    transcript_id = transcript_id or f"xlsx-replay-{_text(source.get('drive_file_id')) or 'report'}"
    duration = float(duration_minutes or (max(row["end"] for row in rows) / 60.0))
    utterances = [{
        "id": row["id"], "index": index, "start": row["start"], "end": row["end"],
        "speaker": row["speaker"], "text": row["text"], "raw_text": row["text"],
        "timestamp": f"[{row['timestamp']}]",
    } for index, row in enumerate(rows)]

    setups: OrderedDict[str, dict[str, Any]] = OrderedDict()
    deliveries: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for row in rows:
        if row["setup_id"]:
            item = setups.setdefault(row["setup_id"], {
                "id": row["setup_id"], "rows": [], "tags": row["cta_element"],
                "setup_evidence": {"row_id": row["id"], "quote_es": row["setup_quote"], "quote_ru": row["translation"]},
            })
            item["rows"].append(row["id"])
        if row["delivery_id"]:
            item = deliveries.setdefault(row["delivery_id"], {
                "id": row["delivery_id"], "rows": [], "route": row["route"],
                "verdict": row["delivery_verdict"], "proof": row["proof"],
            })
            item["rows"].append(row["id"])

    setup_audit = _uncovered(summary)
    setup_starts = [next(row["start"] for row in rows if row["id"] == item["rows"][0]) for item in setups.values()]
    delivery_starts = [next(row["start"] for row in rows if row["id"] == item["rows"][0]) for item in deliveries.values()]
    setup_categories: dict[str, int] = {}
    for row in rows:
        for category in row["cta_element"]:
            setup_categories[category] = setup_categories.get(category, 0) + 1
    metrics = {
        "setup": {
            "total": _number(_summary_value(summary, 5, 1), len(setups)),
            "average_gap_seconds": _seconds(_summary_value(summary, 5, 3)) or _average_gap(setup_starts),
            "categories": [{"label": key, "count": value} for key, value in setup_categories.items()],
        },
        "delivery": {
            "total": _number(_summary_value(summary, 5, 2), len(deliveries)),
            "full": sum(item["verdict"] == "Полный" for item in deliveries.values()),
            "partial": sum(item["verdict"] == "Частичный" for item in deliveries.values()),
            "average_gap_seconds": _seconds(_summary_value(summary, 5, 4)) or _average_gap(delivery_starts),
        },
        "utilization": {"uncovered": _number(_summary_value(summary, 5, 5), len(setup_audit))},
        "setup_audit": setup_audit,
    }
    cta_rows = [{
        "id": row["id"], "cta_setup": int(bool(row["cta_element"] or row["cta_quote"])),
        "cta_delivery": "Да" if row["delivery_verdict"] == "Полный" else "Частично" if row["delivery_verdict"] else "",
        "cta_element": row["cta_element"], "cta_quote": row["cta_quote"],
    } for row in rows]
    negative_rows = [{"id": row["id"], "is_negative": int(row["negative"]), "negative_quote_ru": row["negative_quote"] or row["translation"]} for row in rows]
    interaction_rows = [{"id": row["id"], "interaction_types": row["interaction"] or ["none"]} for row in rows]
    benefit_rows = [{"id": row["id"], "vip_benefits": row["benefits"]} for row in rows]
    compliance_rows = [{"id": row["id"], "topics": row["compliance_topics"], "entities": row["compliance_entities"]} for row in rows]
    visual_tasks = [{
        "task_id": f"xlsx-replay-{row['id']}", "row_id": row["id"],
        "source_mentions": [{"row_id": row["id"]}],
    } for row in rows if row["visual_first"] or row["visual_shifted"] or row["visual_delivery"]]
    visual = {"transcript_id": transcript_id, "tasks": visual_tasks}
    events = {"transcript_id": transcript_id, "setups": list(setups.values()), "deliveries": list(deliveries.values())}
    proof = {"transcript_id": transcript_id, "deliveries": [{"delivery_id": key, "status": item["proof"] or "Не подтверждено"} for key, item in deliveries.items()]}
    transcript = {
        "transcript_id": transcript_id,
        "title": _text(source.get("file_name") or transcript_id),
        "date": _text(source.get("created_time") or ""),
        "duration": duration,
        "url": fireflies_url or f"https://app.fireflies.ai/view/{transcript_id}",
        "utterances": utterances,
    }
    translation = {"transcript_id": transcript_id, "rows": [{"id": row["id"], "translation_ru": row["translation"]} for row in rows]}
    base_sheet_url, gid = _sheet_base_url(sheet_url)
    significant_ids = collect_significant_row_ids(
        cta_rows=cta_rows, negative_rows=negative_rows, interaction_rows=interaction_rows,
        benefit_rows=benefit_rows, compliance_rows=compliance_rows, events=events, visual=visual,
    )
    row_by_id = {row["id"]: row for row in rows}
    row_links = {
        row_id: {"row": row_by_id[row_id]["excel_row"], "cell": f"B{row_by_id[row_id]['excel_row']}", "url": f"{base_sheet_url}#gid={gid}&range=B{row_by_id[row_id]['excel_row']}"}
        for row_id in sorted(significant_ids) if row_id in row_by_id
    }
    manifest = {"version": "report-replay-1", "spreadsheet_url": sheet_url, "transcript_sheet_gid": gid, "row_links": row_links}
    workbook.close()

    output_dir.mkdir(parents=True, exist_ok=True)
    write_json(output_dir / "transcript.json", transcript)
    write_json(output_dir / "stream_metrics.json", metrics)
    write_json(output_dir / "setups_deliveries.json", events)
    write_json(output_dir / "cta_annotation.json", {"transcript_id": transcript_id, "rows": cta_rows})
    write_json(output_dir / "negative_annotation.json", {"transcript_id": transcript_id, "rows": negative_rows})
    write_json(output_dir / "interaction_annotation.json", {"transcript_id": transcript_id, "rows": interaction_rows})
    write_json(output_dir / "vip_benefits_annotation.json", {"transcript_id": transcript_id, "rows": benefit_rows})
    write_json(output_dir / "compliance_annotation.json", {"transcript_id": transcript_id, "rows": compliance_rows})
    write_json(output_dir / "translation.json", translation)
    write_json(output_dir / "delivery_screenshot_proof.json", proof)
    write_json(output_dir / "google_sheet_manifest.json", manifest)
    write_json(output_dir / "source_context.json", source)
    write_json(output_dir / "providers" / "agy_gemini" / "visual_cta_analysis.json", visual)
    return {"output_dir": str(output_dir), "transcript_id": transcript_id, "rows": len(rows), "significant_rows": len(significant_ids), "sheet_url": sheet_url}


def replay_report(
    xlsx_path: Path,
    output_dir: Path,
    *,
    sheet_url: str,
    source: dict[str, Any],
    duration_minutes: float | None = None,
    transcript_id: str | None = None,
    fireflies_url: str | None = None,
) -> dict[str, Any]:
    build_replay_artifacts(
        xlsx_path, output_dir, sheet_url=sheet_url, source=source,
        duration_minutes=duration_minutes, transcript_id=transcript_id, fireflies_url=fireflies_url,
    )
    return build_manager_report(output_dir, source)
