"""Approved, source-traceable examples used by the streamer coaching post."""
from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any

from .core import PipelineError, read_json, write_json


LIBRARY_SCHEMA_VERSION = 1
KINDS = {
    "cta": {"after_trade_result", "after_market_analysis", "before_entry_or_signal"},
    "interaction": {"opening_greeting", "audience_question", "comment_prompt", "like_prompt", "subscription_prompt"},
    "vip": {"signals", "education", "ai_bot", "vip_sessions", "free_access", "trader_community", "promo_or_contest"},
}


_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+")
_ORAL_FILLER_RE = re.compile(r"(?:[,;:]?\s+(?:готово|понятно|окей|ок|лист[о]?|бро))\s*[.!?]?\s*$", re.IGNORECASE)
_WHOLE_WORD_MARKERS = {
    "бот", "vip", "вип", "telegram", "телеграм", "телеграмм", "tiktok",
    "linktree", "start", "старт", "ai",
}
_CTA_ROUTE_MARKERS = {
    "profile_link": ("профил", "тик ток", "tiktok", "ссылк", "linktree", "описани"),
    "vip_access": ("vip", "вип", "сообщество", "сообществ", "групп"),
    "telegram_destination": ("telegram", "телеграм", "телеграмм", "бот"),
    "required_action": ("напиш", "пиш", "сообщени", "сообщить", "нажм", "нажима", "выбер", "перейд", "выполн", "шаг", "start", "старт", "заход", "открой", "вступ", "попасть", "доступ", "зарегистр"),
}


def _sentences(text: str) -> list[str]:
    """Return compact sentence-like units without changing their wording."""
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    if not normalized:
        return []
    return [part.strip() for part in _SENTENCE_SPLIT_RE.split(normalized) if part.strip()]


def _clean_phrase(text: str) -> str:
    return _ORAL_FILLER_RE.sub("", text).strip()


def _marker_hits(sentence: str, markers: tuple[str, ...]) -> bool:
    lowered = sentence.casefold()
    for marker in markers:
        if marker in _WHOLE_WORD_MARKERS:
            # Match inflected forms (боту, бота) without matching a substring
            # inside an unrelated word such as "работе".
            if re.search(rf"(?<!\w){re.escape(marker)}\w*", lowered, re.IGNORECASE):
                return True
        elif marker in lowered:
            return True
    return False


def _compact_matching_unit(sentence: str, markers: tuple[str, ...]) -> str:
    """Shorten a long annotated sentence without inventing or reordering text."""
    if len(sentence) <= 180:
        return sentence
    pieces = [part.strip() for part in re.split(r"\s*[:;]\s*|\s*,\s+", sentence) if part.strip()]
    matching = [part for part in pieces if len(part) >= 24 and _marker_hits(part, markers)]
    if matching:
        return max(matching, key=lambda part: (len(part), -pieces.index(part)))
    return sentence


def extract_candidate_phrase(texts: list[str], *, kind: str, example_type: str) -> str:
    """Extract a short, source-grounded phrase suitable for human review and reuse.

    CTA candidates retain only route-bearing sentences. Other candidates retain the
    strongest sentence for their annotation instead of copying the whole utterance.
    """
    units = [(index, sentence) for index, text in enumerate(texts) for sentence in _sentences(text)]
    if not units:
        return ""
    if kind == "cta":
        selected: list[tuple[int, str]] = []
        covered: set[str] = set()
        # Keep only actionable route sentences. This prevents a nearby mention of
        # Telegram, a result, or a contest from becoming part of the example.
        while len(selected) < 3 and covered != set(_CTA_ROUTE_MARKERS):
            candidates = [
                item for item in units if item not in selected
                and (hits := {name for name, markers in _CTA_ROUTE_MARKERS.items() if _marker_hits(item[1], markers)} - covered)
                and (
                    "required_action" in {name for name, markers in _CTA_ROUTE_MARKERS.items() if _marker_hits(item[1], markers)}
                    or {"profile_link", "vip_access"}.issubset(
                        {name for name, markers in _CTA_ROUTE_MARKERS.items() if _marker_hits(item[1], markers)}
                    )
                )
            ]
            if not candidates:
                break
            def candidate_key(item: tuple[int, str]) -> tuple[int, int, int]:
                all_hits = {name for name, markers in _CTA_ROUTE_MARKERS.items() if _marker_hits(item[1], markers)}
                return (
                    len(all_hits - covered) * 3 + len(all_hits),
                    int("required_action" in all_hits),
                    -item[0],
                )
            chosen = max(candidates, key=candidate_key)
            selected.append(chosen)
            covered.update(name for name, markers in _CTA_ROUTE_MARKERS.items() if _marker_hits(chosen[1], markers))
        if not selected:
            selected = units[:1]
        selected.sort(key=lambda item: item[0])
        return " ".join(_clean_phrase(sentence) for _, sentence in selected if _clean_phrase(sentence)).strip()

    # Annotation types are deliberately mapped to their most useful linguistic
    # signal, so a long utterance does not become a misleading library example.
    type_markers = {
        "opening_greeting": ("добрый", "привет", "вечер", "утр", "добро пожаловать"),
        "audience_question": ("кто", "напиш", "вопрос", "из какого", "скажите"),
        "comment_prompt": ("напиш", "коммент", "ответ", "скажите"),
        "like_prompt": ("лайк", "нравится", "тап", "сердеч"),
        "subscription_prompt": ("подпис", "следовать", "фоллов"),
        "signals": ("сигнал", "вход", "операц"),
        "education": ("уч", "обуч", "стратег", "курс", "разбор"),
        "ai_bot": ("бот", "искусственн", "сканер", "генератор", "ai"),
        "vip_sessions": ("сесс", "торговл", "торговать"),
        "free_access": ("бесплат", "беспл", "без оплаты"),
        "trader_community": ("сообще", "комьюнит", "участник"),
        "promo_or_contest": ("бонус", "промокод", "розыгр", "приз", "конкурс"),
    }
    markers = type_markers.get(example_type, ())
    matching = [item for item in units if _marker_hits(item[1], markers)]
    chosen = matching[:1] or units[:1]
    return _clean_phrase(_compact_matching_unit(chosen[0][1], markers))


def default_library_path() -> Path:
    return Path(__file__).with_name("coach_examples.json")


def validate_examples(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict) or value.get("schema_version") != LIBRARY_SCHEMA_VERSION:
        raise PipelineError("Coach example library schema is invalid")
    raw = value.get("examples")
    if not isinstance(raw, list):
        raise PipelineError("Coach example library examples must be a list")
    result: list[dict[str, Any]] = []
    ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise PipelineError("Coach example must be an object")
        identifier = str(item.get("id") or "").strip()
        kind = str(item.get("kind") or "").strip()
        example_type = str(item.get("type") or "").strip()
        text = str(item.get("text_ru") or "").strip()
        source = item.get("source")
        if not identifier or identifier in ids or kind not in KINDS or example_type not in KINDS[kind] or not text:
            raise PipelineError(f"Invalid coach example: {identifier or '<missing id>'}")
        if not isinstance(source, dict) or not any(
            str(source.get(field) or "").strip() for field in ("transcript_id", "report_id")
        ):
            raise PipelineError(f"Coach example {identifier} has no transcript or report source")
        if not isinstance(source.get("utterance_ids"), list) or not source["utterance_ids"]:
            raise PipelineError(f"Coach example {identifier} has no source utterances")
        if kind == "cta" and item.get("route_version") != "vip-bot-v1":
            raise PipelineError(f"CTA example {identifier} must use route_version vip-bot-v1")
        ids.add(identifier)
        result.append({
            "id": identifier, "kind": kind, "type": example_type, "text_ru": text,
            "text_source": str(item.get("text_source") or "").strip(),
            "language": str(item.get("language") or "es"), "source": source,
            "route_version": item.get("route_version"), "approved": bool(item.get("approved")),
        })
    return result


def load_approved_examples(path: Path | None = None) -> list[dict[str, Any]]:
    examples = validate_examples(read_json(path or default_library_path()))
    return [item for item in examples if item["approved"]]


def select_examples(examples: list[dict[str, Any]], *, kind: str, rng: random.Random) -> list[dict[str, Any]]:
    """Choose at most two different approved types, then one example per type."""
    eligible = [item for item in examples if item["kind"] == kind]
    by_type: dict[str, list[dict[str, Any]]] = {}
    for item in eligible:
        by_type.setdefault(item["type"], []).append(item)
    types = sorted(by_type)
    rng.shuffle(types)
    selected: list[dict[str, Any]] = []
    for example_type in types[:2]:
        choices = sorted(by_type[example_type], key=lambda item: item["id"])
        selected.append(rng.choice(choices))
    return selected


def select_report_examples(transcript_id: str, path: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    # A deterministic seed is deliberate: the first generated artifact is durable,
    # while rebuilding it on another host still selects the same approved examples.
    rng = random.Random(f"coach-examples-v1:{transcript_id}")
    examples = load_approved_examples(path)
    return {kind: select_examples(examples, kind=kind, rng=rng) for kind in sorted(KINDS)}


def write_library(path: Path, examples: list[dict[str, Any]]) -> None:
    """Used by the Sheet-import command after human approval."""
    value = {"schema_version": LIBRARY_SCHEMA_VERSION, "examples": examples}
    validate_examples(value)
    write_json(path, value)


def candidate_rows(output_dir: Path) -> list[dict[str, Any]]:
    """Extract review candidates; no candidate is automatically production-approved."""
    from .core import read_json
    transcript = read_json(output_dir / "transcript.json")
    translations = {str(row.get("id")): str(row.get("translation_ru") or "") for row in read_json(output_dir / "translation.json").get("rows", [])}
    events = read_json(output_dir / "setups_deliveries.json")
    benefits = {str(row.get("id")): row.get("vip_benefits") or [] for row in read_json(output_dir / "vip_benefits_annotation.json").get("rows", [])}
    interactions = {str(row.get("id")): row.get("interaction_types") or [] for row in read_json(output_dir / "interaction_annotation.json").get("rows", [])}
    proof = {str(row.get("delivery_id")): str(row.get("status") or "") for row in read_json(output_dir / "delivery_screenshot_proof.json").get("deliveries", [])}
    rows: list[dict[str, Any]] = []
    for delivery in events.get("deliveries", []):
        route = set(delivery.get("route") or [])
        if route >= {"tiktok_profile", "profile_link", "vip_access", "telegram_destination", "required_action"} and proof.get(str(delivery.get("id"))) == "Полностью подтверждено":
            ids = [str(item) for item in delivery.get("rows") or []]
            text = extract_candidate_phrase([translations.get(item, "") for item in ids], kind="cta", example_type="after_trade_result")
            if text:
                rows.append({"kind": "cta", "type": "after_trade_result", "text_ru": text, "utterance_ids": ids, "route_version": "vip-bot-v1"})
    for row in transcript.get("utterances") or []:
        row_id = str(row.get("id") or "")
        text = translations.get(row_id, "").strip()
        for tag in interactions.get(row_id, []):
            mapping = {"greeting": "opening_greeting", "chat_request": "audience_question", "call_to_like": "like_prompt", "call_to_subscription": "subscription_prompt"}
            if tag in mapping and text:
                example_type = mapping[tag]
                rows.append({"kind": "interaction", "type": example_type, "text_ru": extract_candidate_phrase([text], kind="interaction", example_type=example_type), "utterance_ids": [row_id]})
        for benefit in benefits.get(row_id, []):
            mapping = {"signal_ai_tools": "ai_bot", "education_support": "education", "extra_daily_sessions": "vip_sessions", "free_access": "free_access", "trader_community": "trader_community", "deposit_promocodes": "promo_or_contest"}
            if benefit in mapping and text:
                example_type = mapping[benefit]
                rows.append({"kind": "vip", "type": example_type, "text_ru": extract_candidate_phrase([text], kind="vip", example_type=example_type), "utterance_ids": [row_id]})
    return rows


REVIEW_HEADERS = (
    "Approved", "ID", "Kind", "Type", "Text RU", "Language", "Transcript ID",
    "Utterance IDs", "Google Sheet URL", "Route version",
)


def write_candidates_workbook(output_dir: Path, destination: Path) -> Path:
    try:
        from openpyxl import Workbook
    except ImportError as exc:  # pragma: no cover
        raise PipelineError("openpyxl is required to create coach example review workbooks") from exc
    report = read_json(output_dir / "manager_report.json")
    candidates = candidate_rows(output_dir)
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Candidates"
    worksheet.append(list(REVIEW_HEADERS))
    for index, item in enumerate(candidates, start=1):
        worksheet.append([
            "", f"candidate-{report['transcript_id']}-{index:04d}", item["kind"], item["type"], item["text_ru"], "es",
            report["transcript_id"], ",".join(item["utterance_ids"]), report.get("google_sheet_url") or "", item.get("route_version") or "",
        ])
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    for column, width in {"A": 12, "B": 42, "C": 16, "D": 30, "E": 90, "F": 12, "G": 32, "H": 35, "I": 52, "J": 18}.items():
        worksheet.column_dimensions[column].width = width
    destination.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(destination)
    return destination


def import_approved_workbook(workbook_path: Path) -> list[dict[str, Any]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise PipelineError("openpyxl is required to import coach example review workbooks") from exc
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    if "Candidates" not in workbook.sheetnames:
        raise PipelineError("Coach example review workbook must contain Candidates worksheet")
    sheet = workbook["Candidates"]
    headers = [str(cell.value or "").strip() for cell in next(sheet.iter_rows(min_row=1, max_row=1))]
    if tuple(headers) != REVIEW_HEADERS:
        raise PipelineError("Coach example review workbook headers are invalid")
    result: list[dict[str, Any]] = []
    for row in sheet.iter_rows(min_row=2, values_only=True):
        values = dict(zip(REVIEW_HEADERS, row))
        if str(values["Approved"] or "").strip().casefold() not in {"yes", "да", "true", "1", "approved"}:
            continue
        kind = str(values["Kind"] or "").strip()
        item = {
            "id": str(values["ID"] or "").strip(), "kind": kind, "type": str(values["Type"] or "").strip(),
            "text_ru": str(values["Text RU"] or "").strip(), "language": str(values["Language"] or "es").strip(),
            "approved": True, "route_version": str(values["Route version"] or "").strip() or None,
            "source": {"transcript_id": str(values["Transcript ID"] or "").strip(), "utterance_ids": [part.strip() for part in str(values["Utterance IDs"] or "").split(",") if part.strip()], "sheet_url": str(values["Google Sheet URL"] or "").strip()},
        }
        result.append(item)
    validate_examples({"schema_version": LIBRARY_SCHEMA_VERSION, "examples": result})
    return result
