"""Deterministic streamer coaching post with one bounded AGY language pass."""
from __future__ import annotations

import hashlib
import html
import os
import json
import random
import re
from pathlib import Path
from typing import Any

from .core import PipelineError, call_agy_text, call_hydra, read_json, stable_json, write_json
from .example_library import default_library_path, load_approved_examples
from .language_detection import detect_transcript_language
from .config import resolve_streamer_language

def _streamer_language_runtime_root(output_dir: Path) -> Path:
    override = os.environ.get("STREAM_QUALITY_RUNTIME_ROOT")
    return Path(override) if override else output_dir.parent.parent
from .telegram import report_chunks


COACH_PROMPT_VERSION = "coach-copy-placeholders-2026-09-14.3"
_STATUS_EMOJI = {"good": "🟢", "attention": "🟡", "critical": "🔴"}
_STATUS_RANK = {"good": 0, "attention": 1, "critical": 2}
_ROUTE_LABELS = {
    "profile_link": "ссылка/Linktree", "vip_access": "доступ в VIP",
    "telegram_destination": "Telegram", "required_action": "действие через VIP-бота",
}
_MANAGER_ROUTE_COLUMNS = {"ПР": "profile_link", "VIP": "vip_access", "ТГ": "telegram_destination", "Д": "required_action"}
_PRIORITY = (
    "vip_route", "cta_cadence", "visual_proof",
    "audience_contact", "subscriptions", "likes", "vip_value",
)
_URL_RE = re.compile(r"(?:https?://|www\.)", re.IGNORECASE)
_FORBIDDEN_MARKUP_RE = re.compile(r"(?:<[^>]+>|\*\*|__|`|\[[^\]]+\]\([^)]*\))")
_HTML_TAG_RE = re.compile(r"<\s*(/?)\s*([a-zA-Z0-9]+)(?:\s+[^>]*)?>")
_SPOKEN_COLOUR_RE = re.compile(
    r"\b(?:зел[её]н\w*|ж[её]лт\w*|красн\w*|green|yellow|red|"
    r"verde\w*|amarill\w*|roj\w*|hijau|kuning|merah|amarel\w*|vermelh\w*)\b",
    re.IGNORECASE,
)
_STYLE_REFERENCE_RU = """<b>📊 Анализ стрима</b>

🟡 <b>🎯 CTA — 10 CTA / 25 setup</b>
<b>Цель:</b> превращать сильные торговые моменты в переходы зрителей в VIP. После подходящего момента зрителю нужны понятное приглашение и следующий шаг.

🟢 <b>Торговые моменты — 15 / 15</b>
За стрим создано 15 торговых моментов. Сохраняйте этот темп.

<b>Перевод зрителей в VIP</b>
🔴 <b>Полнота CTA — 1 / 10</b>
Проговаривайте полный путь до VIP-бота и следующее действие.
<blockquote>Ребята, заходите в мой профиль TikTok, нажимайте на ссылку в Linktree, затем переходите в Telegram и пишите боту: «Хочу в VIP». После этого отправьте свой ID и следуйте дальнейшим инструкциям.</blockquote>
🟡 <b>Визуальное подтверждение — 7 / 10</b>
Показывайте весь путь на телефоне или компьютере при каждом приглашении.

🟡 <b>Общение со зрителями — 2 / 3</b>
Чаще вовлекайте зрителей вопросами и регулярно напоминайте про лайки.

🟡 <b>Демонстрация ценности VIP — 3 / 7</b>
Раскрывайте разные стороны VIP: сигналы, обучение, инструменты, торговые сессии и поддержку сообщества.

<b>Что исправить на следующем стриме — 3 / 8</b>
1. После торгового момента сразу проговаривайте путь в VIP.
2. Показывайте этот путь на экране.
3. Чаще вовлекайте зрителей вопросами."""
_LABELS = {
    "ru": {
        "title": "📊 Анализ стрима", "trading": "Торговые моменты",
        "vip_parent": "Перевод зрителей в VIP", "complete": "Полнота CTA",
        "visual": "Визуальное подтверждение", "audience": "Общение со зрителями",
        "vip_value": "Демонстрация ценности VIP", "actions": "Что исправить на следующем стриме",
        "retain": "Что сохранить на следующем стриме",
    },
    "es": {
        "title": "📊 Análisis del stream", "trading": "Momentos de trading",
        "vip_parent": "Conversión de espectadores a VIP", "complete": "CTA completo",
        "visual": "Confirmación visual", "audience": "Interacción con los espectadores",
        "vip_value": "Demostración del valor de VIP", "actions": "Qué mejorar en el próximo stream",
        "retain": "Qué mantener en el próximo stream",
    },
    "id": {
        "title": "📊 Analisis livestream", "trading": "Momen trading",
        "vip_parent": "Mengalihkan penonton ke VIP", "complete": "Kelengkapan CTA",
        "visual": "Konfirmasi visual", "audience": "Interaksi dengan penonton",
        "vip_value": "Menunjukkan manfaat VIP", "actions": "Yang perlu diperbaiki di livestream berikutnya",
        "retain": "Yang perlu dipertahankan di livestream berikutnya",
    },
    "en": {
        "title": "📊 Stream analysis", "trading": "Trading moments",
        "vip_parent": "Moving viewers to VIP", "complete": "CTA completeness",
        "visual": "Visual confirmation", "audience": "Audience interaction",
        "vip_value": "Showing VIP value", "actions": "What to improve in the next stream",
        "retain": "What to keep in the next stream",
    },
    "pt": {
        "title": "📊 Análise da live", "trading": "Momentos de trading",
        "vip_parent": "Conversão de espectadores para o VIP", "complete": "CTA completo",
        "visual": "Confirmação visual", "audience": "Interação com os espectadores",
        "vip_value": "Demonstração do valor do VIP", "actions": "O que melhorar na próxima live",
        "retain": "O que manter na próxima live",
    },
}
_EXAMPLE_INTRO = {
    "ru": "Например:",
    "es": "Por ejemplo:",
    "id": "Contohnya:",
    "en": "For example:",
    "pt": "Por exemplo:",
}
_MODEL_EXAMPLE_INTRO_RE = re.compile(
    r"(?:Например|Por ejemplo|Contohnya|For example|Por exemplo)\s*:\s*"
    r"(?=\{\{example_[a-z0-9_]+\}\})",
    re.IGNORECASE,
)
_ROUTE_HTML = {
    "ru": "<b>Путь в VIP:</b> TikTok-профиль → ссылка/Linktree → Telegram → сообщение VIP-боту → выполнение следующего шага бота.",
    "es": "<b>Ruta a VIP:</b> perfil de TikTok → enlace/Linktree → Telegram → mensaje al bot VIP → completar el siguiente paso del bot.",
    "id": "<b>Jalur ke VIP:</b> profil TikTok → tautan/Linktree → Telegram → kirim pesan ke bot VIP → ikuti langkah berikutnya dari bot.",
    "en": "<b>Path to VIP:</b> TikTok profile → link/Linktree → Telegram → message the VIP bot → complete the bot's next step.",
    "pt": "<b>Caminho para o VIP:</b> perfil do TikTok → link/Linktree → Telegram → mensagem para o bot VIP → concluir o próximo passo do bot.",
}
def _level(value: float | None, green: float, attention: float, *, inverse: bool = False) -> str:
    if value is None:
        return "critical"
    if inverse:
        return "good" if value <= green else "attention" if value <= attention else "critical"
    return "good" if value >= green else "attention" if value >= attention else "critical"


def _interaction_value(report: dict[str, Any], identifier: str) -> float | None:
    for row in report.get("interaction") or []:
        if row.get("id") == identifier:
            value = row.get("average_gap_seconds")
            return float(value) if int(row.get("count") or 0) and value is not None else None
    return None


def _gap_display(value: float | None) -> str:
    if value is None:
        return "отсутствуют"
    seconds = max(0, int(round(value)))
    return f"{seconds // 60}:{seconds % 60:02d}"


def _route_gaps(report: dict[str, Any]) -> list[str]:
    supplied = report.get("delivery_route_gaps")
    if isinstance(supplied, dict):
        return [code for code in _ROUTE_LABELS if int(supplied.get(code) or 0) > 0]
    counts: dict[str, int] = {code: 0 for code in _ROUTE_LABELS}
    for delivery in report.get("deliveries") or []:
        for raw in delivery.get("missing") or []:
            code = _MANAGER_ROUTE_COLUMNS.get(str(raw), str(raw))
            if code in counts:
                counts[code] += 1
    return [code for code in _ROUTE_LABELS if counts[code] > 0]


def _vip_categories(report: dict[str, Any]) -> tuple[list[str], list[str], int]:
    rows = [item for item in report.get("vip_benefits") or [] if str(item.get("id") or "")]
    counts = {str(item["id"]): int(item.get("count") or 0) for item in rows}
    present = [(identifier, count) for identifier, count in counts.items() if count > 0]
    dominant = [identifier for identifier, _ in sorted(present, key=lambda item: (-item[1], item[0]))[:3]]
    missing = [identifier for identifier, count in counts.items() if count == 0]
    if not missing and present:
        minimum = min(count for _, count in present)
        missing = [identifier for identifier, count in present if count == minimum]
    return dominant, missing[:3], len(present)


def build_coach_fact_pack(report: dict[str, Any]) -> dict[str, Any]:
    """Compute every coach decision from the manager report before AGY sees it."""
    kpi = report["kpi"]
    setup_total = int(kpi.get("setup_total") or 0)
    cta_total = int(kpi.get("delivery_total") or 0)
    full_cta = min(cta_total, max(0, int(kpi.get("delivery_full") or 0)))
    visual = min(cta_total, max(0, int(kpi.get("delivery_visual_confirmed") or 0)))
    dominant, underused, benefit_count = _vip_categories(report)
    statuses = {
        "cta_cadence": _level(kpi.get("delivery_average_gap_seconds"), 300, 420, inverse=True),
        "vip_route": _level(full_cta / cta_total if cta_total else None, .8, .5),
        "visual_proof": _level(visual / cta_total if cta_total else None, .8, .7),
        "audience_contact": _level((kpi.get("audience_contact") or {}).get("max_gap_seconds"), 120, 240, inverse=True),
        "likes": _level(_interaction_value(report, "call_to_like"), 300, 420, inverse=True),
        "subscriptions": _level(_interaction_value(report, "call_to_subscription"), 300, 420, inverse=True),
        "vip_value": _level(float(benefit_count), 4, 2),
    }
    cta_gap = float(kpi["delivery_average_gap_seconds"]) if kpi.get("delivery_average_gap_seconds") is not None else None
    audience_gap = (kpi.get("audience_contact") or {}).get("max_gap_seconds")
    audience_gap = float(audience_gap) if audience_gap is not None else None
    likes_gap = _interaction_value(report, "call_to_like")
    subscriptions_gap = _interaction_value(report, "call_to_subscription")
    observations = {
        "cta_cadence": {"measured_display": _gap_display(cta_gap), "target_display": "не более 5:00", "verdict": statuses["cta_cadence"]},
        "setup_count": {"measured_display": str(setup_total), "target_display": "15", "verdict": "good" if setup_total >= 15 else "attention" if setup_total >= 10 else "critical"},
        "vip_route": {"measured_display": f"{full_cta} / {cta_total}", "target_display": "не менее 80%", "verdict": statuses["vip_route"]},
        "visual_proof": {"measured_display": f"{visual} / {cta_total}", "target_display": "не менее 80%", "verdict": statuses["visual_proof"]},
        "audience_contact": {"measured_display": _gap_display(audience_gap), "target_display": "не более 2:00", "verdict": statuses["audience_contact"]},
        "likes": {"measured_display": _gap_display(likes_gap), "target_display": "не более 5:00", "verdict": statuses["likes"]},
        "subscriptions": {"measured_display": _gap_display(subscriptions_gap), "target_display": "не более 5:00", "verdict": statuses["subscriptions"]},
        "vip_value": {"measured_display": str(benefit_count), "target_display": "не менее 4 категорий", "verdict": statuses["vip_value"]},
    }
    return {
        "transcript_id": str(report["transcript_id"]), "statuses": statuses,
        "observations": observations,
        "facts": {
            "cta_total": cta_total, "setup_total": setup_total, "full_cta": full_cta,
            "visual_confirmed": visual, "missing_route_stages": _route_gaps(report),
            "dominant_vip_categories": dominant, "underused_vip_categories": underused,
            "vip_category_count": benefit_count,
        },
        "active_aspects": [code for code in _PRIORITY if statuses[code] != "good"],
    }


def _choose(
    examples: list[dict[str, Any]],
    types: set[str],
    seed: str,
    *,
    excluded: set[str] | None = None,
    max_items: int = 1,
) -> list[dict[str, Any]]:
    excluded = excluded or set()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in examples:
        if item["type"] in types and item["id"] not in excluded:
            grouped.setdefault(item["type"], []).append(item)
    rng = random.Random(seed)
    choices_by_type = sorted(grouped)
    rng.shuffle(choices_by_type)
    return [rng.choice(sorted(grouped[item_type], key=lambda item: item["id"])) for item_type in choices_by_type[:max_items]]


def select_problem_examples(fact_pack: dict[str, Any], examples: list[dict[str, Any]] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Select only examples that answer active weaknesses; never ask a model to invent one."""
    examples = examples if examples is not None else load_approved_examples()
    transcript_id = str(fact_pack["transcript_id"])
    active = set(fact_pack.get("active_aspects") or [])
    selected: dict[str, list[dict[str, Any]]] = {"trading_cta": [], "route_cta": [], "interaction": [], "vip": []}
    used: set[str] = set()
    cta_types = {"after_trade_result", "after_market_analysis", "before_entry_or_signal"}
    selected["route_cta"] = _choose(examples, cta_types, f"coach-v2:{transcript_id}:route")
    used.update(item["id"] for item in selected["route_cta"])
    interaction_types: set[str] = set()
    if "audience_contact" in active:
        interaction_types.update({"opening_greeting", "audience_question", "comment_prompt"})
    if "likes" in active:
        interaction_types.add("like_prompt")
    if "subscriptions" in active:
        interaction_types.add("subscription_prompt")
    if interaction_types:
        selected["interaction"] = _choose(examples, interaction_types, f"coach-v2:{transcript_id}:interaction")
    if "vip_value" in active:
        selected["vip"] = _choose(examples, set(fact_pack["facts"].get("underused_vip_categories") or []), f"coach-v2:{transcript_id}:vip")
    return selected


def build_coach_generation_payload(
    fact_pack: dict[str, Any],
    selected: dict[str, list[dict[str, Any]]],
    output_languages: list[str],
) -> dict[str, Any]:
    """Build language-specific views while keeping metrics and decisions shared."""
    section_sources = {
        "trading_moments": selected.get("trading_cta") or [],
        "cta_completeness": selected.get("route_cta") or [],
        "audience": selected.get("interaction") or [],
        "vip_value": selected.get("vip") or [],
    }
    variants: dict[str, Any] = {}
    for language in output_languages:
        labels = _LABELS[language]
        facts = fact_pack["facts"]
        statuses = fact_pack["statuses"]
        audience_good = sum(statuses[code] == "good" for code in ("audience_contact", "likes", "subscriptions"))
        audience_status = max((statuses[code] for code in ("audience_contact", "likes", "subscriptions")), key=_STATUS_RANK.get)
        setup_status = "good" if facts["setup_total"] >= 15 else "attention" if facts["setup_total"] >= 10 else "critical"
        sections: list[dict[str, Any]] = []
        for section_id, items in section_sources.items():
            examples = []
            for item in items:
                if language == "ru":
                    text = str(item.get("text_ru") or "").strip()
                elif str(item.get("language") or "").lower() == language:
                    text = str(item.get("text_source") or "").strip()
                    text = re.sub(r"^Speaker\s+\d+\s*:\s*", "", text, flags=re.IGNORECASE)
                else:
                    continue
                if text:
                    examples.append({"id": item["id"], "type": item["type"], "text": text})
            sections.append({"id": section_id, "examples": examples})
        active_count = len(fact_pack["active_aspects"])
        action_label = labels["actions"] if active_count else labels["retain"]
        action_count = min(5, active_count) if active_count else 2
        headings = [
            f"<b>{labels['title']}</b>",
            f"{_STATUS_EMOJI[statuses['cta_cadence']]} <b>🎯 CTA — {facts['cta_total']}</b>",
            f"{_STATUS_EMOJI[setup_status]} <b>{labels['trading']} — {facts['setup_total']} / 15</b>",
            f"<b>{labels['vip_parent']}</b>",
            f"{_STATUS_EMOJI[statuses['vip_route']]} <b>{labels['complete']} — {facts['full_cta']} / {facts['cta_total']}</b>",
            f"{_STATUS_EMOJI[statuses['visual_proof']]} <b>{labels['visual']} — {facts['visual_confirmed']} / {facts['cta_total']}</b>",
            f"{_STATUS_EMOJI[audience_status]} <b>{labels['audience']} — {audience_good} / 3</b>",
            f"{_STATUS_EMOJI[statuses['vip_value']]} <b>{labels['vip_value']} — {facts['vip_category_count']} / 7</b>",
            f"<b>{action_label} — {action_count} / 8</b>",
        ]
        variants[language] = {
            "language": language,
            "locked_headings_html": headings,
            "locked_route_html": _ROUTE_HTML[language],
            "sections": sections,
            "required_example_ids": [
                item["id"] for section in sections for item in section["examples"]
            ],
        }
    return {
        "fact_pack": fact_pack,
        "output_languages": list(output_languages),
        "style_reference_ru": _STYLE_REFERENCE_RU,
        "variants": variants,
        "max_characters_per_variant": 4300,
        "allowed_html_tags": ["b", "blockquote"],
        "section_rules": {
            "cta": "State the measured CTA rhythm. If it meets the target, only confirm and preserve it; otherwise explain that strong moments must lead to an invitation.",
            "trading_moments": "State the number of trading moments against the target of 15.",
            "cta_completeness": "State full CTA count and require the complete spoken route. Include every supplied example.",
            "visual_confirmation": "State visual confirmation count and require showing the route on a phone or computer. Keep this separate from spoken completeness.",
            "audience": "Assess direct contact, like prompts, and subscription prompts in plain language. Include supplied examples for weak indicators.",
            "vip_value": "State how many benefit categories were covered and either preserve variety or require broader coverage.",
            "next_actions": "Give one separate action per active problem, including distinct actions for spoken route completeness and visual demonstration.",
        },
    }


def _full_html_prompt(payload: dict[str, Any]) -> str:
    return f"""Return one JSON object only: {{"variants":{{"ru":{{"html":"..."}}}}}}.

Write the complete Telegram coaching report in every language listed in output_languages in one response. The audience is a livestreamer who needs a short, simple report about their own stream and concrete advice. Match the section shape, brevity, and plain report voice of style_reference_ru; its numbers and quotations are illustrative and are not facts for this report. Copy the structure of locked_headings_html exactly and in order. Copy locked_route_html exactly once below CTA completeness. Copy every supplied example text exactly inside one <blockquote>; examples are approved phrases from other streamers and must never be attributed to the current streamer.

Use only fact_pack. Keep all facts, numbers, ratios, emoji, and conclusions equivalent across language variants. Do not calculate new metrics or invent events, causes, quotes, or advice unrelated to active_aspects. Under "Moving viewers to VIP", discuss CTA completeness and visual confirmation separately. Give separate final actions for spoken route completeness and visual demonstration when each appears in active_aspects.

For a result that meets its target, give only a short confirmation and tell the streamer to preserve the practice. For every result below target, explain plainly what needs improvement and include all supplied examples for that section. If a variant has no example for a section, omit the example and continue.

Colour is conveyed only by the emoji fixed in headings. Never name or refer to green, yellow, red, or colour zones in prose in any language. Do not use greetings, introductory filler, interjections, metaphors, technical implementation terms, or oppositions such as "not X, but Y". This is a report, not a dialogue.

Use only <b> and <blockquote> tags. Return no Markdown. Each html value must be at most 4300 characters.

Immediately before returning, verify that every ID in each variant's required_example_ids is represented by its exact supplied example text in one <blockquote>. Examples in different sections are not interchangeable and none may be omitted.

INPUT:
{stable_json(payload)}"""


def _variant_examples(contract: dict[str, Any]) -> list[str]:
    return [
        str(item["text"])
        for section in contract.get("sections") or []
        for item in section.get("examples") or []
    ]


_COPY_KEYS = ("cta_cadence", "trading_moments", "cta_completeness", "visual_confirmation", "audience", "vip_value")
_PLACEHOLDER_RE = re.compile(r"\{\{([a-z_][a-z0-9_]*)\}\}")


def _copy_section_values(fact_pack: dict[str, Any]) -> dict[str, dict[str, str]]:
    facts = fact_pack["facts"]
    observations = fact_pack["observations"]
    return {
        "cta_cadence": {
            "cta_total": str(facts["cta_total"]),
            "average_gap": observations["cta_cadence"]["measured_display"],
            "target_gap": "5:00",
        },
        "trading_moments": {
            "setup_total": str(facts["setup_total"]), "setup_target": "15",
        },
        "cta_completeness": {
            "full_cta": str(facts["full_cta"]), "cta_total": str(facts["cta_total"]), "target_percent": "80%",
        },
        "visual_confirmation": {
            "visual_confirmed": str(facts["visual_confirmed"]), "cta_total": str(facts["cta_total"]), "target_percent": "80%",
        },
        "audience": {
            "audience_gap": observations["audience_contact"]["measured_display"], "audience_target": "2:00",
            "likes_gap": observations["likes"]["measured_display"],
            "subscriptions_gap": observations["subscriptions"]["measured_display"], "prompt_target": "5:00",
        },
        "vip_value": {
            "vip_category_count": str(facts["vip_category_count"]), "vip_category_total": "7", "vip_category_target": "4",
        },
    }


def build_coach_copy_payload(
    fact_pack: dict[str, Any],
    output_languages: list[str],
    selected_by_language: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """Expose final verdicts to the model without asking it to reproduce report markup."""
    statuses = fact_pack["statuses"]
    observations = fact_pack["observations"]
    setup_verdict = fact_pack["observations"]["setup_count"]["verdict"]
    audience_verdict = max((statuses[code] for code in ("audience_contact", "likes", "subscriptions")), key=_STATUS_RANK.get)
    values = _copy_section_values(fact_pack)
    sections = {
        "cta_cadence": {
            "verdict": statuses["cta_cadence"],
            "required_meaning": "confirm and preserve the CTA rhythm" if statuses["cta_cadence"] == "good" else "CTA are too infrequent; use strong trading moments for invitations",
        },
        "trading_moments": {
            "verdict": setup_verdict,
            "required_meaning": "confirm and preserve the number of trading moments" if setup_verdict == "good" else "create more trading moments to reach the target",
        },
        "cta_completeness": {
            "verdict": statuses["vip_route"],
            "required_meaning": "confirm and preserve the complete spoken route" if statuses["vip_route"] == "good" else "the spoken route is incomplete; require saying every route step and the next bot action",
        },
        "visual_confirmation": {
            "verdict": statuses["visual_proof"],
            "required_meaning": "confirm and preserve route demonstrations" if statuses["visual_proof"] == "good" else "visual proof is insufficient; require showing the route on a second phone or computer",
        },
        "audience": {
            "verdict": audience_verdict,
            "indicator_verdicts": {code: statuses[code] for code in ("audience_contact", "likes", "subscriptions")},
            "required_meaning": (
                ("Direct contact meets the target; preserve it. " if statuses["audience_contact"] == "good" else "The direct-contact gap is too long; shorten the gap with questions and direct replies. ")
                + ("Likes meet the target; preserve their frequency. " if statuses["likes"] == "good" else "Like requests are too infrequent; shorten the gap between them. ")
                + (
                    "Subscriptions meet the target; preserve their frequency. " if statuses["subscriptions"] == "good"
                    else "Subscriptions are absent; add regular subscription requests. " if observations["subscriptions"]["measured_display"] == "отсутствуют"
                    else "Subscription requests are too infrequent; shorten the gap between them. "
                )
                + "Confirm only good request frequency and improve only weak indicators. "
                "Never claim that audience, likes, or subscriptions are growing."
            ),
        },
        "vip_value": {
            "verdict": statuses["vip_value"],
            "required_meaning": "confirm and preserve the variety of VIP benefits" if statuses["vip_value"] == "good" else "explain a wider variety of VIP benefits",
        },
    }
    for key, section in sections.items():
        section["values"] = values[key]
        section["required_placeholders"] = list(values[key])
        styles = ("result_first", "kpi_comparison", "action_then_reason", "progress_summary")
        digest = hashlib.sha256(f"{fact_pack['transcript_id']}:{key}".encode("utf-8")).digest()
        section["variation_style"] = styles[digest[0] % len(styles)]
    sections["cta_completeness"]["required_placeholders"].append("canonical_route")
    example_sources = {
        "cta_completeness": "route_cta", "audience": "interaction", "vip_value": "vip",
    }
    examples_by_language: dict[str, dict[str, list[dict[str, str]]]] = {}
    selected_by_language = selected_by_language or {}
    for language in output_languages:
        selected = selected_by_language.get(language) or {}
        language_examples: dict[str, list[dict[str, str]]] = {key: [] for key in _COPY_KEYS}
        for section_key, source_key in example_sources.items():
            for index, item in enumerate(selected.get(source_key) or [], 1):
                text = str(item.get("text_ru") if language == "ru" else item.get("text_source") or "").strip()
                if not text:
                    continue
                language_examples[section_key].append({
                    "id": str(item["id"]), "role": "approved example from another streamer",
                    "placeholder": f"example_{section_key}_{index}", "text": text,
                })
        examples_by_language[language] = language_examples
    output_contract_by_language: dict[str, dict[str, Any]] = {}
    for language in output_languages:
        output_contract_by_language[language] = {}
        for key in _COPY_KEYS:
            example_names = [
                item["placeholder"] for item in examples_by_language[language][key]
            ]
            output_contract_by_language[language][key] = {
                "must_include_placeholders": [*sections[key]["required_placeholders"], *example_names],
                "placeholder_syntax": "exactly {{name}} with two opening and two closing braces",
            }
    return {
        "output_languages": list(output_languages),
        "sections": sections,
        "active_aspects": list(fact_pack["active_aspects"]),
        "examples_by_language": examples_by_language,
        "output_contract_by_language": output_contract_by_language,
        "style_reference_ru": _STYLE_REFERENCE_RU,
        "response_schema": {
            "variants": {
                "<language>": {**{key: "one compact report passage" for key in _COPY_KEYS}, "actions": ["short action"]}
            }
        },
        "rules": [
            "The verdicts are final decisions made by code. Never reassess or contradict them.",
            "Write for livestreamers using plain everyday language and no technical terms.",
            "Write each section as a varied complete report passage of one to four sentences using every required {{placeholder}} exactly as named. Never print factual numbers directly.",
            "For every non-good result, include an explicit practical recommendation in that section and repeat its core action in actions.",
            "In CTA completeness, place {{canonical_route}} after the recommendation and before any example.",
            "When a section has an approved example, place its {{example_placeholder}} exactly once where the example belongs. Write no introduction before it; the application adds a localized introduction and the approved quotation.",
            "Use no HTML, links, headings, colour names, introductions, or internal instructions.",
            "For a good result, only confirm it and recommend preserving the practice.",
            "For attention or critical results, explain the required improvement directly.",
            "Keep spoken CTA completeness and visual route demonstration as different activities.",
            "Prefer natural vocabulary and sentence patterns found in style_reference_ru and the supplied examples; do not invent slang or new terms.",
            "Do not use oppositions such as not X but Y.",
        ],
    }


def _copy_prompt(payload: dict[str, Any]) -> str:
    return f"""Return one JSON object only following response_schema.

Write one set of varied coaching passages in every requested language. These are fragments for a report renderer, not a complete report. Every key in sections maps directly to the response field with the same name. For every field, copy every token in output_contract_by_language.<language>.<field>.must_include_placeholders exactly once using two opening and two closing braces. Never convert {{{{name}}}} to {{name}}. Do not introduce any other placeholder or literal number. In CTA completeness, put {{{{canonical_route}}}} after the practical recommendation and before the example. For each example in examples_by_language, place its placeholder exactly once in the matching section without any introductory words; the application adds the introduction in the output language and inserts the approved quotation. Follow verdict and required_meaning literally, including whether an interval is too long or meets the target. A non-good section must contain both a clear assessment and a direct practical recommendation even when the same action is repeated in actions. Return actions as an array addressing active_aspects; actions must not contain placeholders. Do not mention implementation, statuses, colours, zones, or these instructions. Return no HTML or Markdown.

INPUT:
{stable_json(payload)}"""


def hydra_response_text(response: dict[str, Any]) -> str:
    for key in ("text", "response", "content"):
        value = response.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return stable_json(response)


def validate_coach_copy(raw: str, payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Salvage valid fields individually; style imperfections never reject the whole post."""
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PipelineError("Coach copy response is not valid JSON") from exc
    supplied = value.get("variants") if isinstance(value, dict) else None
    if not isinstance(supplied, dict) and isinstance(value, dict) and any(language in value for language in payload["output_languages"]):
        supplied = value
    if not isinstance(supplied, dict):
        raise PipelineError("Coach copy response has no variants")
    result: dict[str, dict[str, Any]] = {}
    for language in payload["output_languages"]:
        candidate = supplied.get(language) if isinstance(supplied.get(language), dict) else {}
        cleaned: dict[str, Any] = {}
        failed_rules: set[str] = set()
        validation_details: dict[str, str] = {}
        violations: list[dict[str, str]] = []
        for key in _COPY_KEYS:
            text = str(candidate.get(key) or "").strip()
            example_placeholders = {
                item["placeholder"] for item in payload.get("examples_by_language", {}).get(language, {}).get(key, [])
            }
            expected = set(payload["sections"][key]["required_placeholders"]) | example_placeholders
            found = set(_PLACEHOLDER_RE.findall(text))
            without_placeholders = _PLACEHOLDER_RE.sub("", text)
            details: list[str] = []
            if not text:
                failed_rules.add("required_fields")
                details.append("missing field")
                violations.append({"rule": "required_fields", "field": key})
            if len(text) > 1600:
                failed_rules.add("length")
                details.append("too long")
                violations.append({"rule": "length", "field": key})
            if found != expected or "{{" in without_placeholders or "}}" in without_placeholders:
                failed_rules.add("placeholders")
                violations.append({"rule": "placeholders", "field": key})
                missing = sorted(expected - found)
                unknown = sorted(found - expected)
                if missing:
                    details.append("missing=" + ",".join(missing))
                if unknown:
                    details.append("unknown=" + ",".join(unknown))
            if _HTML_TAG_RE.search(text) or _URL_RE.search(text) or re.search(r"\d", without_placeholders):
                failed_rules.add("forbidden_content")
                details.append("markup, URL, or literal number")
                violations.append({"rule": "forbidden_content", "field": key})
            if details:
                validation_details[key] = ";".join(details)
            cleaned[key] = text
        raw_actions = candidate.get("actions")
        actions = raw_actions if isinstance(raw_actions, list) else [raw_actions] if isinstance(raw_actions, str) else []
        cleaned_actions = [str(item).strip() for item in actions]
        if (
            not cleaned_actions or len(cleaned_actions) > 5
            or any(not item or len(item) > 300 or re.search(r"(?:<|https?://|\d|\{\{|\}\})", item) for item in cleaned_actions)
        ):
            failed_rules.add("actions")
            validation_details["actions"] = "one or more actions are missing or invalid"
            violations.append({"rule": "actions", "field": "actions"})
        cleaned["actions"] = cleaned_actions
        cleaned["_validation"] = {
            "failed_rules": sorted(failed_rules), "details": validation_details, "violations": violations,
        }
        result[language] = cleaned
    return result


def _copy_failed_rules(copy: dict[str, dict[str, Any]]) -> set[str]:
    return {
        rule
        for variant in copy.values()
        for rule in variant.get("_validation", {}).get("failed_rules", [])
    }


def _copy_violation_count(copy: dict[str, dict[str, Any]]) -> int:
    return sum(len(variant.get("_validation", {}).get("violations", [])) for variant in copy.values())


def _corrective_copy_prompt(payload: dict[str, Any], copy: dict[str, dict[str, Any]]) -> str:
    diagnostics = {
        language: variant.get("_validation", {}) for language, variant in copy.items()
    }
    return _copy_prompt(payload) + "\n\nCORRECTION REQUIRED:\n" + stable_json(diagnostics)


def _render_copy_template(template: str, values: dict[str, str], trusted_html: dict[str, str] | None = None) -> str:
    trusted_html = trusted_html or {}
    template = _MODEL_EXAMPLE_INTRO_RE.sub("", template)
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in trusted_html:
            return trusted_html[name]
        if name in values:
            return html.escape(values[name])
        return match.group(0)
    return _PLACEHOLDER_RE.sub(replace, html.escape(template))


def render_coach_variants(
    fact_pack: dict[str, Any],
    selected_by_language: dict[str, dict[str, list[dict[str, Any]]]],
    copy: dict[str, dict[str, Any]],
    output_languages: list[str],
) -> dict[str, dict[str, str]]:
    base = build_coach_generation_payload(fact_pack, selected_by_language["ru"], output_languages)
    result: dict[str, dict[str, str]] = {}
    for language in output_languages:
        one = build_coach_generation_payload(fact_pack, selected_by_language[language], [language])
        contract = one["variants"][language]
        headings = contract["locked_headings_html"]
        values = _copy_section_values(fact_pack)
        prose = copy[language]
        actions = prose.get("actions") or []
        action_label = _LABELS[language]["actions"] if fact_pack["active_aspects"] else _LABELS[language]["retain"]
        headings[8] = f"<b>{action_label} — {len(actions)} / 8</b>"
        examples = {section["id"]: section.get("examples") or [] for section in contract["sections"]}
        trusted_examples = {
            f"example_{section_id}_{index}": (
                f"{_EXAMPLE_INTRO[language]} <blockquote>{html.escape(str(item['text']))}</blockquote>"
            )
            for section_id, items in examples.items()
            for index, item in enumerate(items, 1)
        }
        trusted_examples["canonical_route"] = contract["locked_route_html"]
        rendered = {
            key: _render_copy_template(prose[key], values[key], trusted_examples)
            for key in _COPY_KEYS
        }
        lines = [headings[0], "", headings[1], rendered["cta_cadence"], "", headings[2], rendered["trading_moments"]]
        lines.extend(["", headings[3], headings[4], rendered["cta_completeness"]])
        lines.extend(["", headings[5], rendered["visual_confirmation"], "", headings[6], rendered["audience"]])
        lines.extend(["", headings[7], rendered["vip_value"]])
        lines.extend(["", headings[8], *[f"{index}. {text}" for index, text in enumerate(actions, 1)]])
        result[language] = {"html": "\n".join(lines).strip()}
    return result


def validate_coach_variants(raw: str, payload: dict[str, Any]) -> dict[str, dict[str, str]]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PipelineError("Coach response is not valid JSON") from exc
    expected_languages = list(payload["output_languages"])
    variants = value.get("variants") if isinstance(value, dict) else None
    if not isinstance(variants, dict) or set(variants) != set(expected_languages):
        raise PipelineError("Coach response languages do not match the request")
    result: dict[str, dict[str, str]] = {}
    for language in expected_languages:
        item = variants.get(language)
        rendered = item.get("html") if isinstance(item, dict) else None
        if not isinstance(rendered, str) or not rendered.strip():
            raise PipelineError(f"Coach {language} HTML is missing")
        rendered = re.sub(r"<br\s*/?>", "\n", rendered, flags=re.IGNORECASE).strip()
        if len(rendered) > int(payload["max_characters_per_variant"]):
            raise PipelineError(f"Coach {language} HTML exceeds Telegram limit")
        for match in _HTML_TAG_RE.finditer(rendered):
            if match.group(2).lower() not in set(payload["allowed_html_tags"]) or match.group(0) not in {
                "<b>", "</b>", "<blockquote>", "</blockquote>",
            }:
                raise PipelineError(f"Coach {language} HTML contains forbidden markup")
        contract = payload["variants"][language]
        positions: list[int] = []
        generated_prose = rendered
        for heading in contract["locked_headings_html"]:
            if rendered.count(heading) != 1:
                raise PipelineError(f"Coach {language} locked heading is missing or changed")
            positions.append(rendered.index(heading))
            generated_prose = generated_prose.replace(heading, "")
        if positions != sorted(positions):
            raise PipelineError(f"Coach {language} sections are out of order")
        route = str(contract["locked_route_html"])
        if rendered.count(route) != 1:
            raise PipelineError(f"Coach {language} locked route is missing or changed")
        generated_prose = generated_prose.replace(route, "")
        for example in _variant_examples(contract):
            quote = f"<blockquote>{html.escape(example)}</blockquote>"
            if rendered.count(quote) != 1:
                raise PipelineError(f"Coach {language} approved example is missing or changed")
            generated_prose = generated_prose.replace(quote, "")
        if _SPOKEN_COLOUR_RE.search(generated_prose):
            raise PipelineError(f"Coach {language} uses spoken colour status language")
        result[language] = {"html": rendered}
    return result


def _hydra_full_html(payload: dict[str, Any], output_dir: Path) -> tuple[dict[str, dict[str, str]], dict[str, Any]]:
    response, metadata = call_hydra(
        _full_html_prompt(payload), output_dir / "ai" / "coach_html" / "deepseek-fallback",
        "coach", model="deepseek-v4-pro", reasoning_effort="medium",
    )
    raw = str(response["text"]) if isinstance(response.get("text"), str) else stable_json(response)
    return validate_coach_variants(raw, payload), metadata


def _language_prompt(fact_pack: dict[str, Any], selected: dict[str, list[dict[str, Any]]]) -> str:
    examples = [
        {"id": item["id"], "kind": item["kind"], "type": item["type"], "text_ru": item["text_ru"]}
        for values in selected.values() for item in values
    ]
    payload = dict(fact_pack)
    payload["selected_examples"] = examples
    return f"""Return one JSON object only. Contract: {COACH_PROMPT_VERSION}.

Write short Russian coaching language for a livestreamer. The application renders all numbers, colours, headings, route instructions and approved examples.
Return exactly {{"setup_comment":"...","vip_conversion_comment":"...","audience_comment":"...","vip_value_comment":"...","next_actions":[{{"code":"...","text":"..."}}]}}.
Use only active_aspects and facts. Never add numbers, scores, timecodes, links, quotations, causes, models, technical terms, HTML, Markdown, or route steps. Do not rewrite selected examples.
Each non-empty comment states one direct conclusion and one practical requirement. Leave a comment empty when its aspect is good. next_actions contain distinct codes from active_aspects only, ordered by importance, with direct actions for the next stream.

FACT_PACK:
{stable_json(payload)}"""


def validate_coach_language(raw: str, fact_pack: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PipelineError("Coach AGY response is not valid JSON") from exc
    required = {"setup_comment", "vip_conversion_comment", "audience_comment", "vip_value_comment", "next_actions"}
    if not isinstance(value, dict) or set(value) != required:
        raise PipelineError("Coach AGY response has invalid keys")
    for key in required - {"next_actions"}:
        text = value[key]
        if not isinstance(text, str) or len(text.strip()) > 500:
            raise PipelineError("Coach AGY comment is invalid")
        if any(character.isdigit() for character in text):
            raise PipelineError("Coach AGY comment has numeric claim")
        if _URL_RE.search(text) or _FORBIDDEN_MARKUP_RE.search(text):
            raise PipelineError("Coach AGY comment has forbidden markup or link")
    actions = value["next_actions"]
    active = list(fact_pack.get("active_aspects") or [])
    allowed_codes = set(active) if active else {"retain_cta", "retain_route", "retain_audience", "retain_vip"}
    minimum, maximum = (min(3, len(active)), min(5, len(active))) if active else (2, 3)
    if not isinstance(actions, list) or not minimum <= len(actions) <= maximum:
        raise PipelineError("Coach AGY actions have invalid count")
    used: set[str] = set()
    normalized: list[dict[str, str]] = []
    for action in actions:
        if not isinstance(action, dict):
            raise PipelineError("Coach AGY invalid action")
        code, text = action.get("code"), action.get("text")
        if not isinstance(code, str) or code not in allowed_codes or code in used or not isinstance(text, str) or not text.strip() or len(text.strip()) > 300:
            raise PipelineError("Coach AGY invalid action")
        if any(character.isdigit() for character in text):
            raise PipelineError("Coach AGY action has numeric claim")
        if _URL_RE.search(text) or _FORBIDDEN_MARKUP_RE.search(text):
            raise PipelineError("Coach AGY action has forbidden markup or link")
        used.add(code)
        normalized.append({"code": code, "text": text.strip()})
    return {key: value[key].strip() for key in required - {"next_actions"}} | {"next_actions": normalized}


def _deepseek_language(fact_pack: dict[str, Any], selected: dict[str, list[dict[str, Any]]], output_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Use the existing Hydra transport only after the bounded AGY pass failed."""
    payload, metadata = call_hydra(
        _language_prompt(fact_pack, selected),
        output_dir / "ai" / "coach_language" / "deepseek-fallback",
        "coach",
        model="deepseek-v4-pro",
        reasoning_effort="medium",
    )
    if isinstance(payload.get("text"), str):
        raw = str(payload["text"])
    elif isinstance(payload.get("response"), str):
        raw = str(payload["response"])
    else:
        raw = stable_json(payload)
    return validate_coach_language(raw, fact_pack), metadata


def _route_sentence(missing: list[str]) -> str:
    if not missing:
        return "Полный маршрут соблюдён: TikTok-профиль → ссылка/Linktree → Telegram → сообщение VIP-боту → выполнение следующего шага бота."
    labels = ["<b>" + html.escape(_ROUTE_LABELS[code]) + "</b>" for code in missing]
    return "В CTA чаще всего отсутствуют: " + ", ".join(labels) + "."


def coach_chunks(rendered: str) -> list[str]:
    """Split at paragraph boundaries before using Telegram's generic splitter."""
    blocks = [block for block in rendered.split("\n\n") if block.strip()]
    chunks: list[str] = []
    current: list[str] = []
    for block in blocks:
        candidate = "\n\n".join([*current, block])
        candidate_chunks = report_chunks(candidate)
        if len(candidate_chunks) == 1:
            current.append(block)
            continue
        if current and current[-1].lstrip().startswith("<b>"):
            # A large first paragraph must travel with its pending section
            # heading; the preceding section is already complete.
            heading = current.pop()
            if current:
                chunks.extend(report_chunks("\n\n".join(current)))
            chunks.extend(report_chunks("\n\n".join((heading, block))))
            current = []
            continue
        if current:
            chunks.extend(report_chunks("\n\n".join(current)))
            current = []
        chunks.extend(report_chunks(block))
    if current:
        chunks.extend(report_chunks("\n\n".join(current)))
    return chunks


def _render(fact_pack: dict[str, Any], language: dict[str, Any], selected: dict[str, list[dict[str, Any]]]) -> str:
    facts, statuses = fact_pack["facts"], fact_pack["statuses"]
    icon = lambda code: _STATUS_EMOJI[statuses[code]]
    quote = lambda item: f"<blockquote>{html.escape(str(item['text_ru']))}</blockquote>"
    setup_status = "good" if facts["setup_total"] >= 15 else "attention" if facts["setup_total"] >= 10 else "critical"
    audience_good = sum(statuses[code] == "good" for code in ("audience_contact", "likes", "subscriptions"))
    audience_status = max((statuses[code] for code in ("audience_contact", "likes", "subscriptions")), key=_STATUS_RANK.get)
    lines = [
        "<b>📊 Анализ стрима</b>",
        f"{icon('cta_cadence')} <b>🎯 CTA — {facts['cta_total']} CTA / {facts['setup_total']} setup</b>",
        "<b>Цель:</b> превращать сильные торговые моменты в понятный переход зрителя в VIP.",
        f"{_STATUS_EMOJI[setup_status]} <b>Торговые моменты — {facts['setup_total']} / 15</b>",
        f"Создано <b>{facts['setup_total']}</b> торговых моментов при цели <b>15</b>.",
    ]
    lines.append(html.escape(language["setup_comment"]) if language["setup_comment"] else "Использование торговых моментов соответствует требованиям. <b>Сохраните эту связку на следующем стриме.</b>")
    for item in selected["trading_cta"]:
        lines.extend(["<b>Пример CTA после торгового момента:</b>", quote(item)])
    lines += [
        "<b>Перевод зрителей в VIP</b>",
        f"{icon('vip_route')} <b>Полнота CTA — {facts['full_cta']} / {facts['cta_total']}</b>",
        _route_sentence(facts["missing_route_stages"]),
        "<b>Путь в VIP:</b> TikTok-профиль → ссылка/Linktree → Telegram → сообщение VIP-боту → выполнение следующего шага бота.",
    ]
    if language["vip_conversion_comment"]:
        lines.append(html.escape(language["vip_conversion_comment"]))
    elif statuses["vip_route"] == "good":
        lines.append("Полный путь проговаривается достаточно последовательно. <b>Сохраните эту практику.</b>")
    for item in selected["route_cta"]:
        lines.extend(["<b>Пример полного CTA:</b>", quote(item)])
    lines.extend([
        f"{icon('visual_proof')} <b>Визуальное подтверждение — {facts['visual_confirmed']} / {facts['cta_total']}</b>",
        "Показывайте весь путь на телефоне или компьютере при каждом приглашении." if statuses["visual_proof"] != "good" else "Визуальная демонстрация соответствует требованиям. <b>Сохраните эту практику.</b>",
    ])
    lines.append(f"{_STATUS_EMOJI[audience_status]} <b>Общение со зрителями — {audience_good} / 3</b>")
    lines.append(html.escape(language["audience_comment"]) if language["audience_comment"] else "Контакт с аудиторией, лайки и подписка поддерживаются в нужном ритме. <b>Сохраните этот темп.</b>")
    for item in selected["interaction"]:
        lines.extend(["<b>Пример вовлечения:</b>", quote(item)])
    lines.append(f"{icon('vip_value')} <b>Демонстрация ценности VIP — {facts['vip_category_count']} / 7</b>")
    lines.append(html.escape(language["vip_value_comment"]) if language["vip_value_comment"] else "Ценность VIP раскрывается достаточно разнообразно. <b>Сохраните баланс преимуществ.</b>")
    for item in selected["vip"]:
        lines.extend(["<b>Пример объяснения ценности VIP:</b>", quote(item)])
    healthy = not fact_pack["active_aspects"]
    lines.append(f"<b>{'Что сохранить на следующем стриме' if healthy else 'Что исправить на следующем стриме'} — {len(language['next_actions'])} / 8</b>")
    lines.extend(f"• {html.escape(item['text'])}" for item in language["next_actions"])
    return "\n\n".join(lines)


def build_coach_report(output_dir: Path) -> dict[str, Any]:
    report = read_json(output_dir / "manager_report.json")
    fact_pack = build_coach_fact_pack(report)
    try:
        transcript = read_json(output_dir / "transcript.json")
        try:
            source_context = read_json(output_dir / "source_context.json")
        except Exception:
            source_context = {}
        folder_id = str(source_context.get("folder_id") or "")
        language, language_source = resolve_streamer_language(
            folder_id, transcript, _streamer_language_runtime_root(output_dir),
            detect=detect_transcript_language,
        )
        detected_language = {
            "language": language,
            "source": language_source,
        }
    except Exception as exc:
        detected_language = {
            "language": None, "source": "resolution_error",
            "error": f"{type(exc).__name__}: {exc}",
        }
    original_language = str(detected_language.get("language") or "")
    output_languages = ["ru"]
    if original_language and original_language != "ru" and original_language in _LABELS:
        output_languages.append(original_language)
    library_path = default_library_path()
    library_error = ""
    previous: dict[str, Any] = {}
    try:
        candidate = read_json(output_dir / "coach_report.json")
        if candidate.get("schema_version") == 3 and candidate.get("transcript_id") == fact_pack["transcript_id"]:
            previous = candidate
    except Exception:
        pass
    preserved = previous.get("selected_examples_by_language")
    if isinstance(preserved, dict) and all(isinstance(preserved.get(language), dict) for language in output_languages):
        selected_by_language = {
            language: {key: list(preserved[language].get(key) or []) for key in ("trading_cta", "route_cta", "interaction", "vip")}
            for language in output_languages
        }
        library_hash = str(previous.get("library_sha256") or "")
    else:
        try:
            examples = load_approved_examples(library_path)
        except Exception as exc:
            examples = []
            library_error = f"{type(exc).__name__}: {exc}"
        selected_by_language = {"ru": select_problem_examples(fact_pack, examples)}
        for language in output_languages[1:]:
            matching = [item for item in examples if str(item.get("language") or "").lower() == language and str(item.get("text_source") or "").strip()]
            selected_by_language[language] = select_problem_examples(fact_pack, matching)
        library_hash = hashlib.sha256(library_path.read_bytes()).hexdigest() if library_path.exists() else ""
    payload = build_coach_copy_payload(fact_pack, output_languages, selected_by_language)
    result: dict[str, Any] = {
        "schema_version": 3, "transcript_id": fact_pack["transcript_id"], "state": "language_generation", "generation_mode": "agy",
        "detected_language": detected_language, "output_languages": output_languages,
        "fact_pack": fact_pack, "selected_examples_by_language": selected_by_language,
        "selected_example_ids": {
            language: [item["id"] for values in selected_by_language[language].values() for item in values]
            for language in output_languages
        },
        "library_sha256": library_hash, "prompt_version": COACH_PROMPT_VERSION,
        "deepseek": {"attempts": 0, "metadata": [], "error": None}, "agy": {"attempts": 0, "metadata": {}, "error": None},
        "variants": {}, "html": "", "chunks": [],
    }
    write_json(output_dir / "coach_report.json", result)
    if library_error:
        result["library_error"] = library_error
    copy: dict[str, dict[str, Any]] | None = None
    last_error: Exception | None = None
    prompt = _copy_prompt(payload)
    for attempt in (1, 2):
        try:
            raw, metadata = call_agy_text(
                prompt,
                output_dir / "ai" / "coach_copy" / COACH_PROMPT_VERSION / f"agy-attempt-{attempt}",
                "coach", force=attempt > 1, max_attempts=1,
            )
            result["agy"]["attempts"] = attempt
            result["agy"]["metadata"] = metadata
            candidate = validate_coach_copy(raw, payload)
            failed_rules = _copy_failed_rules(candidate)
            if not failed_rules or (attempt == 2 and _copy_violation_count(candidate) <= 1):
                copy = candidate
                break
            if attempt == 2:
                raise PipelineError("Coach copy failed multiple validation rules: " + ", ".join(sorted(failed_rules)))
            prompt = _corrective_copy_prompt(payload, candidate)
        except Exception as exc:
            last_error = exc
            if attempt == 2:
                break
    if copy is None:
        result["agy"]["error"] = f"{type(last_error).__name__}: {last_error}"
        try:
            response, metadata = call_hydra(
                _copy_prompt(payload),
                output_dir / "ai" / "coach_copy" / COACH_PROMPT_VERSION / "deepseek-fallback",
                "coach", model="deepseek-v4-pro", reasoning_effort="medium", max_tokens=2600,
                max_attempts=1, cache_contract_version=f"{COACH_PROMPT_VERSION}:deepseek-fallback",
            )
            result["deepseek"]["attempts"] = 1
            result["deepseek"]["metadata"].append(metadata)
            candidate = validate_coach_copy(hydra_response_text(response), payload)
            failed_rules = _copy_failed_rules(candidate)
            if failed_rules and _copy_violation_count(candidate) > 1:
                raise PipelineError(
                    "Coach DeepSeek fallback failed multiple validation rules: "
                    + ", ".join(sorted(failed_rules))
                )
            copy = candidate
            result["generation_mode"] = "deepseek_fallback"
        except Exception as exc:
            result["deepseek"]["error"] = f"{type(exc).__name__}: {exc}"
            write_json(output_dir / "coach_report.json", result)
            raise PipelineError(
                f"Coach generation failed after one retry and DeepSeek fallback: {exc}"
            ) from exc
    result["copy_validation"] = {
        language: copy[language].get("_validation", {"failed_rules": [], "details": {}, "violations": []})
        for language in output_languages
    }
    variants = render_coach_variants(fact_pack, selected_by_language, copy, output_languages)
    result["variants"] = {
        language: {"html": item["html"], "chunks": coach_chunks(item["html"])}
        for language, item in variants.items()
    }
    # Compatibility for existing delivery code and older operational tools.
    result["html"] = result["variants"]["ru"]["html"]
    result["chunks"] = result["variants"]["ru"]["chunks"]
    result["state"] = "ready"
    write_json(output_dir / "coach_report.json", result)
    return result
