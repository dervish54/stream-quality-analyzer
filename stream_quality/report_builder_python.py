"""Portable XLSX builder used on Linux when the internal Node artifact runtime
is not available.

The data contract intentionally mirrors ``build_report.mjs``: two sheets
(``Итог`` and ``Транскрипт``), 26 canonical columns, external IMAGE formulas,
and the same row-map artifact.  Keeping this builder in Python makes the
production pipeline installable from public PyPI dependencies on Ubuntu.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .core import PipelineError, read_json


HEADERS = [
    "Row ID", "Таймкод", "Текст (ES)", "Перевод (RU)", "CTA Element", "CTA Quote",
    "Кадр · Первый · время", "Скрин · Первый", "Кадр · Сдвиг · время", "Скрин · Сдвиг",
    "Negative", "Negative Quote (РУ)", "Setup ID", "Setup Verdict", "Setup Quote (ES)",
    "DS Delivery ID", "Delivery Verdict", "Screenshot Proof", "Route Elements", "Interaction",
    "VIP Benefits", "VLM · Первый", "VLM · Второй", "VLM · Delivery", "Compliance Topics", "Compliance Entities",
]


def _exact_map(artifact: dict[str, Any], transcript_id: str, ids: list[str], mapper) -> dict[str, Any]:
    rows = artifact.get("rows")
    if artifact.get("transcript_id") != transcript_id or not isinstance(rows, list) or len(rows) != len(ids):
        raise PipelineError("Artifact row coverage mismatch")
    if any(not isinstance(row, dict) or row.get("id") != row_id for row, row_id in zip(rows, ids)):
        raise PipelineError("Artifact row order mismatch")
    return {str(row["id"]): mapper(row) for row in rows}


def _event_map(events: list[dict[str, Any]], ids: set[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for event in events or []:
        for row_id in event.get("rows") or []:
            row_id = str(row_id)
            if row_id not in ids or row_id in result:
                raise PipelineError("Invalid event mapping")
            result[row_id] = event
    return result


def _fact_text(facts: dict[str, Any] | None) -> str:
    facts = facts or {}
    values = [*(facts.get("visible_elements") or facts.get("visual_elements") or []), *(facts.get("trading_platforms") or [])]
    return ", ".join(str(value) for value in values)


def _timecode(seconds: Any) -> str:
    if seconds is None or seconds == "":
        return ""
    value = max(0, round(float(seconds)))
    return f"{value // 3600:02d}:{(value % 3600) // 60:02d}:{value % 60:02d}"


def _duration_excel(seconds: Any) -> Any:
    return "—" if seconds is None else float(seconds) / 86400


def _style_workbook(workbook: Any, summary: Any, sheet: Any, last_row: int, summary_last: int, category_last: int) -> None:
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.table import Table, TableStyleInfo

    navy = "173F5F"
    light = "F4F7FA"
    pale = "EAF1F6"
    gold = "FFF9E8"
    green = "EEF7EA"
    red = "FDECEC"
    violet = "F3EEFA"
    blue = "EAF1F6"
    thin = Side(style="thin", color="DCE3EA")
    medium_gold = Side(style="medium", color="D6A100")
    medium_green = Side(style="medium", color="5B8C5A")

    summary.sheet_view.showGridLines = False
    summary.freeze_panes = "A10"
    summary["A1"].font = Font(name="Aptos Display", size=16, bold=True, color="FFFFFF")
    summary["A1"].fill = PatternFill("solid", fgColor=navy)
    summary["A1"].alignment = Alignment(vertical="center")
    summary.row_dimensions[1].height = 32
    for cell in summary[1][:8]:
        cell.fill = PatternFill("solid", fgColor=navy)
    for row in (2, 4, 5):
        for cell in summary[row][:8]:
            cell.alignment = Alignment(vertical="center", wrap_text=True)
    for cell in summary[2][:8]:
        cell.fill = PatternFill("solid", fgColor=pale)
        cell.font = Font(color="36566D", size=10)
    for cell in summary[4][:5]:
        cell.fill = PatternFill("solid", fgColor=navy)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for cell in summary[5][:5]:
        cell.fill = PatternFill("solid", fgColor=light)
        cell.font = Font(bold=True, size=15, color="172033")
        cell.alignment = Alignment(horizontal="center", vertical="center")
    summary["C5"].number_format = "[h]:mm:ss"
    summary["D5"].number_format = "[h]:mm:ss"
    for row in range(8, summary_last + 1):
        for cell in summary[row]:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = Border(bottom=thin)
    for section_row in (8, 17):
        for cell in summary[section_row][:8]:
            cell.fill = PatternFill("solid", fgColor=navy)
            cell.font = Font(bold=True, color="FFFFFF", size=11)
    for col, width in {"A": 18, "B": 18, "C": 27, "D": 27, "E": 18, "F": 4, "G": 20, "H": 20, "I": 15, "J": 15}.items():
        summary.column_dimensions[col].width = width

    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = "C2"
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor=navy)
        cell.font = Font(name="Aptos Display", size=10, bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    sheet.row_dimensions[1].height = 48
    for row in sheet.iter_rows(min_row=2, max_row=last_row, max_col=len(HEADERS)):
        for cell in row:
            cell.font = Font(name="Aptos", size=10, color="172033")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            cell.border = Border(bottom=thin)
    for row in sheet.iter_rows(min_row=2, max_row=last_row, min_col=5, max_col=10):
        for cell in row:
            cell.fill = PatternFill("solid", fgColor=light)
    for row in sheet.iter_rows(min_row=2, max_row=last_row, min_col=11, max_col=12):
        for cell in row:
            cell.fill = PatternFill("solid", fgColor=red)
    for row in sheet.iter_rows(min_row=2, max_row=last_row, min_col=13, max_col=21):
        for cell in row:
            cell.fill = PatternFill("solid", fgColor=gold)
    for row in sheet.iter_rows(min_row=2, max_row=last_row, min_col=22, max_col=24):
        for cell in row:
            cell.fill = PatternFill("solid", fgColor=blue)
    for row in sheet.iter_rows(min_row=2, max_row=last_row, min_col=25, max_col=26):
        for cell in row:
            cell.fill = PatternFill("solid", fgColor=violet)
    widths = [11, 18, 52, 52, 18, 30, 14, 23, 14, 23, 12, 24, 13, 25, 28, 18, 22, 25, 28, 28, 28, 30, 30, 32, 28, 28]
    for index, width in enumerate(widths, 1):
        letter = sheet.cell(1, index).column_letter
        sheet.column_dimensions[letter].width = width
    for row in range(2, last_row + 1):
        if sheet.cell(row, 8).value or sheet.cell(row, 10).value:
            sheet.row_dimensions[row].height = 135

    def add_table(ws: Any, ref: str, name: str) -> None:
        table = Table(displayName=name, ref=ref)
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showFirstColumn=False, showLastColumn=False, showRowStripes=False, showColumnStripes=False)
        ws.add_table(table)

    add_table(summary, f"A9:B{max(9, category_last)}", "SetupCategoryMetricsTable")
    add_table(summary, "D9:E12", "DeliveryCompletenessMetricsTable")
    add_table(summary, "G9:H14", "SetupUtilizationTable")
    add_table(sheet, f"A1:Z{last_row}", "StreamTranscriptTable")

    # Event blocks use a stronger top/bottom border and remain visible after
    # the schema grows.  The event map is attached by build_report below.
    for block_map, first_col, last_col, color, side in getattr(sheet, "_stream_event_blocks", []):
        index = 2
        while index <= last_row:
            event = block_map.get(sheet.cell(index, 1).value)
            if not event:
                index += 1
                continue
            end = index
            while end + 1 <= last_row and block_map.get(sheet.cell(end + 1, 1).value, {}).get("id") == event.get("id"):
                end += 1
            for row in range(index, end + 1):
                for col in range(first_col, last_col + 1):
                    sheet.cell(row, col).fill = PatternFill("solid", fgColor=color)
            for col in range(first_col, last_col + 1):
                sheet.cell(index, col).border = Border(top=side)
                sheet.cell(end, col).border = Border(bottom=side)
            index = end + 1


def build_report(output_dir: Path) -> Path:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Side
    except ImportError as exc:  # pragma: no cover - exercised on a clean host
        raise PipelineError("Python XLSX builder requires openpyxl; install deploy/ubuntu/requirements.txt") from exc

    transcript = read_json(output_dir / "transcript.json")
    transcript_id = str(transcript["transcript_id"])
    source_rows = transcript.get("utterances") or []
    ids = [str(row["id"]) for row in source_rows]
    id_set = set(ids)
    translation = _exact_map(read_json(output_dir / "translation.json"), transcript_id, ids, lambda row: row.get("translation_ru") or "")
    cta = _exact_map(read_json(output_dir / "cta_annotation.json"), transcript_id, ids, lambda row: row)
    negative = _exact_map(read_json(output_dir / "negative_annotation.json"), transcript_id, ids, lambda row: row)
    interaction = _exact_map(read_json(output_dir / "interaction_annotation.json"), transcript_id, ids, lambda row: row.get("interaction_types") or [])
    vip = _exact_map(read_json(output_dir / "vip_benefits_annotation.json"), transcript_id, ids, lambda row: row.get("vip_benefits") or [])
    compliance = _exact_map(read_json(output_dir / "compliance_annotation.json"), transcript_id, ids, lambda row: row)
    events = read_json(output_dir / "setups_deliveries.json")
    setup_map = _event_map(events.get("setups") or [], id_set)
    delivery_map = _event_map(events.get("deliveries") or [], id_set)
    for row_id in delivery_map:
        if cta[row_id].get("cta_delivery") not in {"Да", "Частично"}:
            raise PipelineError(f"Delivery {delivery_map[row_id].get('id')} contains non-delivery {row_id}")
    visual = read_json(output_dir / "providers" / "agy_gemini" / "visual_cta_analysis.json")
    imagekit = read_json(output_dir / "visual_cta_imagekit_manifest.json")
    proof = read_json(output_dir / "delivery_screenshot_proof.json")
    metrics = read_json(output_dir / "stream_metrics.json")
    usage = read_json(output_dir / "model_usage.json")
    source = read_json(output_dir / "source_context.json")
    frame_urls = imagekit.get("frames") or {}
    proof_map = {str(item.get("delivery_id")): item for item in proof.get("deliveries") or []}
    visual_deliveries = {str(item.get("delivery_id")): item for item in visual.get("deliveries") or []}
    tasks_by_row: dict[str, list[dict[str, Any]]] = {}
    for task in visual.get("tasks") or []:
        row_id = str(task.get("row_id") or "")
        if row_id not in delivery_map:
            raise PipelineError(f"Visual task {task.get('task_id')} has no delivery")
        for attempt in task.get("attempts") or []:
            digest = str(attempt.get("frame_sha256") or "")
            if not (frame_urls.get(digest) or {}).get("url"):
                raise PipelineError(f"Missing ImageKit URL for {task.get('task_id')}")
        tasks_by_row.setdefault(row_id, []).append(task)
    for tasks in tasks_by_row.values():
        tasks.sort(key=lambda item: (float(item.get("anchor_seconds") or 0), str(item.get("task_id") or "")))

    display: list[dict[str, Any]] = []
    for row in source_rows:
        row_id = str(row["id"])
        for anchor in tasks_by_row.get(row_id) or [None]:
            setup = setup_map.get(row_id) or {}
            delivery = delivery_map.get(row_id) or {}
            proof_item = proof_map.get(str(delivery.get("id") or ""), {})
            attempts = anchor.get("attempts") or [] if anchor else []
            first = attempts[0] if attempts else None
            shifted = attempts[1] if len(attempts) > 1 else None
            setup_evidence = setup.get("setup_evidence") or {}
            setup_quote = str(setup_evidence.get("quote_es") or "") if setup_evidence.get("row_id") == row_id else ""
            display.append({
                "row_id": row_id,
                "values": [
                    row_id, row.get("timestamp") or "", f"{row.get('speaker', '')}: {row.get('text', '')}", translation[row_id],
                    ", ".join(anchor.get("expected_text_elements") or []) if anchor else "",
                    " | ".join(dict.fromkeys(str(item.get("quote_es")) for item in (anchor.get("source_mentions") or []) if item.get("quote_es"))) if anchor else "",
                    _timecode(first.get("timestamp_seconds")) if first else "", None,
                    _timecode(shifted.get("timestamp_seconds")) if shifted else "", None,
                    bool(negative[row_id].get("is_negative")), negative[row_id].get("negative_quote_ru") or "",
                    setup.get("id") or "", ", ".join(setup.get("tags") or []), setup_quote,
                    delivery.get("id") or "", delivery.get("verdict") or "", proof_item.get("status") or "",
                    ", ".join(delivery.get("route") or []), ", ".join(interaction[row_id]), ", ".join(vip[row_id]),
                    _fact_text(first.get("facts") if first else None), _fact_text(shifted.get("facts") if shifted else None),
                    _fact_text(visual_deliveries.get(str(delivery.get("id") or ""))),
                    ", ".join(compliance[row_id].get("topics") or []), ", ".join(compliance[row_id].get("entities") or []),
                ], "first": first, "shifted": shifted,
            })

    output_dir.mkdir(parents=True, exist_ok=True)
    report_map = {row_id: {"first_report_row": next((i + 2 for i, item in enumerate(display) if item["row_id"] == row_id), None), "report_rows": [i + 2 for i, item in enumerate(display) if item["row_id"] == row_id]} for row_id in ids}
    (output_dir / "report_row_map.json").write_text(json.dumps({"transcript_id": transcript_id, "sheet_name": "Транскрипт", "timecode_column": "B", "rows": report_map}, ensure_ascii=False, indent=2), encoding="utf-8")

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Итог"
    summary.merge_cells("A1:H1")
    summary["A1"] = "CTA — Итог по стриму"
    source_url = str(source.get("drive_file_url") or source.get("google_drive_url") or "")
    summary["A2"] = "Исходный файл:" if source_url else "Исходный файл: недоступно"
    if source_url:
        summary["B2"] = "Открыть исходный файл"
        summary["B2"].hyperlink = source_url
        summary["B2"].style = "Hyperlink"
    summary.append([])
    summary.append(["Всего setup", "Всего delivery", "Средний перерыв между setup", "Средний перерыв между delivery", "Не утилизировано"])
    summary.append([metrics.get("setup", {}).get("total", 0), metrics.get("delivery", {}).get("total", 0), _duration_excel(metrics.get("setup", {}).get("average_gap_seconds")), _duration_excel(metrics.get("delivery", {}).get("average_gap_seconds")), metrics.get("utilization", {}).get("uncovered", 0)])
    summary.merge_cells("A8:B8"); summary["A8"] = "Setup по категории"
    summary.merge_cells("D8:E8"); summary["D8"] = "Delivery по полноте"
    summary.merge_cells("G8:H8"); summary["G8"] = "Утилизация setup"
    categories = [["Категория", "Количество"]] + [[item.get("label", ""), item.get("count", 0)] for item in metrics.get("setup", {}).get("categories", [])]
    for row in categories: summary.append(row + [None] * (8 - len(row)))
    # Put the other two tables in their intended columns.
    summary["D9"], summary["E9"] = "Полнота", "Количество"
    summary["G9"], summary["H9"] = "Статус", "Количество"
    delivery_metrics = [("Полный", metrics.get("delivery", {}).get("full", 0)), ("Частичный", metrics.get("delivery", {}).get("partial", 0)), ("Всего", metrics.get("delivery", {}).get("total", 0))]
    for index, (label, count) in enumerate(delivery_metrics, 10): summary.cell(index, 4, label); summary.cell(index, 5, count)
    for index, (label, count) in enumerate((("Закрыт напрямую", metrics.get("utilization", {}).get("covered_direct", 0)), ("Прощён cooldown", metrics.get("utilization", {}).get("forgiven_cooldown", 0)), ("Не утилизирован", metrics.get("utilization", {}).get("uncovered", 0)), ("Итого", None), ("Отклонение от setup", None)), 10): summary.cell(index, 7, label); summary.cell(index, 8, count)
    summary["H13"] = "=SUM(H10:H12)"; summary["H14"] = "=H13-A5"
    summary.merge_cells("A17:H17"); summary["A17"] = "Неутилизированные setup"
    summary.append(["Setup ID", "Начало", "Конец", "Категории", "Причина"])
    uncovered = [item for item in metrics.get("setup_audit", []) if item.get("status") == "uncovered"]
    for item in uncovered or [{"setup_id": "—", "start_time": "", "end_time": "", "category_labels": [], "_empty": True}]:
        summary.append([item.get("setup_id", "—"), item.get("start_time", ""), item.get("end_time", ""), ", ".join(item.get("category_labels") or []), "Нет delivery в setup + 1 минута и нет cooldown" if not item.get("_empty") else "Нет неутилизированных setup"])
    # Usage is intentionally kept below the audit as in the canonical builder.
    usage_start = summary.max_row + 3
    summary.cell(usage_start, 1, "Расход моделей"); summary.merge_cells(start_row=usage_start, start_column=1, end_row=usage_start, end_column=10)
    usage_head = usage_start + 1
    usage_headers = ["Провайдер", "Модель", "Роли / effort", "Запросы", "Вход, токены", "Выход, токены", "Thinking", "Кэш", "Квота, токены", "Стоимость, ₽"]
    for col, value in enumerate(usage_headers, 1): summary.cell(usage_head, col, value)
    for row_index, item in enumerate(usage.get("rows") or [], usage_head + 1):
        values = [item.get("provider", ""), item.get("model", ""), " · ".join([*(item.get("roles") or []), f"effort: {item.get('reasoning_effort') or '—'}"]), item.get("requests", 0), item.get("input_tokens", 0), item.get("output_tokens", 0), item.get("thinking_tokens", 0), item.get("cache_read_tokens", 0), item.get("quota_tokens", 0), item.get("cost_rub", 0)]
        for col, value in enumerate(values, 1): summary.cell(row_index, col, value)
    category_last = 8 + len(categories)
    summary_last = max(summary.max_row, usage_head + len(usage.get("rows") or []))

    sheet = workbook.create_sheet("Транскрипт")
    sheet.append(HEADERS)
    frame_formulas: list[tuple[int, int, str]] = []
    for item in display:
        values = list(item["values"])
        row_index = sheet.max_row + 1
        sheet.append(values)
        for column, attempt in ((8, item.get("first")), (10, item.get("shifted"))):
            if attempt:
                url = str(frame_urls[str(attempt.get("frame_sha256"))].get("url") or "").replace('"', '""')
                frame_formulas.append((row_index, column, f'=IMAGE("{url}",1)'))
    for row_index, column, formula in frame_formulas: sheet.cell(row_index, column).value = formula
    sheet._stream_event_blocks = [(setup_map, 13, 15, "FFF9E8", Side(style="medium", color="D6A100")), (delivery_map, 16, 20, "EEF7EA", Side(style="medium", color="5B8C5A"))]
    _style_workbook(workbook, summary, sheet, sheet.max_row, summary_last, category_last)
    inspect = {"columns": len(HEADERS), "rows": sheet.max_row, "embedded_frames": 0, "builder": "openpyxl"}
    (output_dir / "unified_report.xlsx.inspect.ndjson").write_text(json.dumps(inspect, ensure_ascii=False) + "\n", encoding="utf-8")
    report = output_dir / "unified_report.xlsx"
    workbook.save(report)
    return report
