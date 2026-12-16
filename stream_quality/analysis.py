from __future__ import annotations

import json
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from .core import (
    PipelineError, Transcript, Utterance, call_agy, call_hydra,
    exact_substring_starts, read_json, stable_json, validate_row_coverage,
    write_json,
)
from .agy_accounts import AGYQuotaExceeded
from .vip_benefit_taxonomy import (
    VIP_BENEFITS_TAXONOMY_VERSION,
    VIP_BENEFIT_TYPES,
    canonicalize_vip_benefits,
    render_vip_benefit_definitions,
)


CTA_PROMPT_VERSION = "cta-agy-2026-09-08.1"
DS_SETUP_PROMPT_VERSION = "ds-setup-prompt-2026-08-30.3"
DS_DELIVERY_PROMPT_VERSION = "ds-delivery-prompt-2026-09-08.1"
NEGATIVE_PROMPT_VERSION = "negative-agy-2026-08-29.2"
INTERACTION_PROMPT_VERSION = "interaction-agy-2026-08-21.2"
TRANSLATION_PROMPT_VERSION = "translation-agy-2026-08-21.1"
VIP_BENEFITS_PROMPT_VERSION = "vip-benefits-agy-2026-08-30.1"
ROUTE_ELEMENTS = {"tiktok_profile", "profile_link", "vip_access", "telegram_destination", "required_action"}
INTERACTION_TYPES = {
    "chat_request", "greeting", "call_to_like", "call_to_subscription",
    "chat_reference", "individual_invite", "none",
}
DEEPSEEK_EVENT_CONCURRENCY = 3
DEEPSEEK_EVENT_TRANSPORT_ATTEMPTS = 3
DEEPSEEK_EVENT_TRANSPORT_JITTER_SECONDS = 1.0
DEEPSEEK_EVENT_SEMANTIC_JITTER_SECONDS = 1.0


def _sleep_before_semantic_retry(completed_attempt: int) -> float:
    delay = 0.5 * completed_attempt + random.uniform(
        0.0, DEEPSEEK_EVENT_SEMANTIC_JITTER_SECONDS,
    )
    time.sleep(delay)
    return delay


class DeepSeekVisualAnchorResolutionError(PipelineError):
    """A valid text event needs a more precise visual-anchor location."""


def _row_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object", "additionalProperties": False, "required": ["rows"],
        "properties": {"rows": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["id", *required],
            "properties": {"id": {"type": "string"}, **properties},
        }}},
    }


CTA_SCHEMA = _row_schema({
    "cta_setup": {"type": "integer", "enum": [0, 1]},
    "cta_delivery": {"type": "string", "enum": ["Да", "Частично", "Нет"]},
}, ["cta_setup", "cta_delivery"])

NEGATIVE_SCHEMA = _row_schema({
    "is_negative": {"type": "integer", "enum": [0, 1]},
    "negative_quote_ru": {"type": "string"},
}, ["is_negative", "negative_quote_ru"])
INTERACTION_SCHEMA = _row_schema({
    "interaction_types": {"type": "array", "items": {"type": "string", "enum": sorted(INTERACTION_TYPES)}, "uniqueItems": True}
}, ["interaction_types"])
TRANSLATION_SCHEMA = _row_schema({"translation_ru": {"type": "string"}}, ["translation_ru"])
VIP_BENEFITS_SCHEMA = _row_schema({
    "vip_benefits": {"type": "array", "items": {"type": "string", "enum": sorted(VIP_BENEFIT_TYPES)}, "uniqueItems": True},
}, ["vip_benefits"])


def _units(transcript: Transcript, target_size: int, context_rows: int) -> list[dict[str, Any]]:
    result = []
    rows = transcript.utterances
    for start in range(0, len(rows), target_size):
        target = rows[start:start + target_size]
        result.append({
            "run_id": f"batch_{len(result)+1:03d}",
            "target": target,
            "before": rows[max(0, start - context_rows):start],
            "after": rows[start + len(target):start + len(target) + context_rows],
        })
    return result


def _payload(rows: list[Utterance]) -> list[dict[str, Any]]:
    return [{"id": r.id, "timestamp": r.timestamp, "speaker": r.speaker, "text": r.text} for r in rows]


def _prompt(contract: str, unit: dict[str, Any]) -> str:
    parts = [contract]
    if unit["before"]:
        parts.append("BEFORE CONTEXT — interpret only, do not return:\n" + json.dumps(_payload(unit["before"]), ensure_ascii=False))
    parts.append("TARGET ROWS — return exactly one item per row in this order:\n" + json.dumps(_payload(unit["target"]), ensure_ascii=False))
    if unit["after"]:
        parts.append("AFTER CONTEXT — interpret only, do not return:\n" + json.dumps(_payload(unit["after"]), ensure_ascii=False))
    return "\n\n".join(parts)


CTA_CONTRACT = f"""Contract {CTA_PROMPT_VERSION}. Analyze Spanish trading livestream rows for a CTA whose target is registration in VIP through a Telegram bot. The complete intended route is TikTok profile -> profile link or Linktree -> Telegram -> message the VIP bot -> follow its next instruction.
Return JSON only in the exact shape {stable_json(CTA_SCHEMA)}.

For every TARGET row independently return:
- cta_setup=1 when the situation creates a natural opportunity to transition into the VIP offer. A setup includes any positive trading result, any genuinely educational explanation or demonstration, any contest/giveaway, any positive result or testimonial from the community, and an audience question about the bot/VIP/performance. A promise to show or explain the access path is also a setup.
- cta_setup=0 for routine market narration, trade-entry instructions, generic questions about trading controls, an isolated product mention, and a spontaneous CTA that was not preceded by a relevant opportunity. Setup and delivery may both equal positive values on the same row.
- cta_delivery="Да" only when this row actively invites the viewer and literally states a complete or nearly complete access route ending in an action with the VIP bot; "Частично" for an active invitation or access instruction with only part of the route; "Нет" for no active invitation. A promise to explain later is not delivery. Instructions for entering a trade are not CTA. Merely describing how a signal bot times a trade is not CTA.

Abstract example: after routine market commentary, "join my VIP via the link in my profile" is a spontaneous partial delivery, but it is not a setup. In contrast, a profitable trade or useful lesson creates setup=1 even if no CTA is spoken yet. Return no explanations and no extra keys."""

NEGATIVE_CONTRACT = f"""Contract {NEGATIVE_PROMPT_VERSION}. Mark meaningful negative behavior in Spanish trading livestream TARGET rows. Return JSON only matching {stable_json(NEGATIVE_SCHEMA)}.
is_negative=1 for direct insults/toxicity, severe streamer frustration, significant financial loss framed negatively, persistent complaints, or an aggressive viewer complaint being engaged with. Use 0 for isolated technical glitches, neutral risk warnings, objective analysis of a losing trade, ordinary uncertainty, or a brief bot delay. Context clarifies meaning but is never copied to another row.
For is_negative=1, negative_quote_ru is a short faithful Russian quotation or paraphrase of the negative phrase; aim for at most seven words. For is_negative=0 return an empty string. Return no explanations."""

INTERACTION_CONTRACT = f"""Contract {INTERACTION_PROMPT_VERSION}. Classify direct interaction with the livestream audience. Return JSON only matching {stable_json(INTERACTION_SCHEMA)}.
Allowed tags: chat_request (asks viewers to write/respond), greeting (greets viewers), call_to_like (asks to like/share), call_to_subscription (asks viewers to follow or subscribe to this creator's account, for example “síganme” or “empiecen a seguirme”), chat_reference (reads or answers a viewer message/question), individual_invite (invites a named/specific viewer), none (no interaction). A request to follow is call_to_subscription, never call_to_like. Use every applicable tag, but never combine none with another tag. Rhetorical trading questions and generic monologue are none. Context is interpretation only. Return no explanations."""

TRANSLATION_CONTRACT = f"""Contract {TRANSLATION_PROMPT_VERSION}. Translate every TARGET Spanish utterance into faithful natural Russian. Preserve names, numbers, links, uncertainty and trading terminology. Do not summarize, merge, omit or explain. Return JSON only matching {stable_json(TRANSLATION_SCHEMA)} and exactly one non-empty translation_ru per TARGET id."""

VIP_BENEFITS_CONTRACT = f"""Contract {VIP_BENEFITS_PROMPT_VERSION}. Analyze Spanish trading livestream rows. For every TARGET row, identify only benefits explicitly presented as belonging to the streamer's own VIP, community, or joinable group. A CTA is not required. Return JSON only matching {stable_json(VIP_BENEFITS_SCHEMA)}.

Allowed aliases:
{render_vip_benefit_definitions()}

Rules:
1. Apply this eligibility gate before every alias: the benefit must be presented as belonging to, available in, or offered to the streamer's VIP/community/joinable group. The TARGET row may say VIP, community, group, members, “there”, or similar; context may establish that reference, but context rows are never returned.
2. Put an alias only on the TARGET row that states the benefit. If one row identifies the VIP and the next says “there are extra streams”, tag only the second row.
3. Do not tag a bot, signal, lesson, explanation, trade review, contest, promo code, broker deposit, or trading session when it is merely used, taught, discussed, or demonstrated on the public stream. The streamer's expertise (“I study the details”) and explaining a pullback entry are not education_support.
4. Creating an account, following the access steps, clicking “Acceso al VIP”, or receiving entry to VIP alone is not free_access. Return [] unless the same TARGET row literally says access is free/no money is charged OR that funding the broker balance is sufficient. Never transfer a free-access claim from another row.
5. Examples: “En el VIP revisamos operaciones y respondo sus preguntas” → education_support. “¿Qué es una compra en retroceso? Esperan la vela…” → []. “Yo estudio los detalles, profesional” → []. “Tienes que crearte la cuenta en acceso al VIP” → []. “En mi grupo están todos mis resultados del año, con fechas; únanse para revisarlos” → trader_community.
6. Multiple aliases are allowed. Return [] when no qualifying benefit is present. Do not infer unstated benefits and do not return explanations or extra keys."""


def _run_annotator(
    transcript: Transcript,
    output_dir: Path,
    artifact_name: str,
    contract: str,
    schema: dict[str, Any],
    target_size: int,
    context_rows: int,
    clean: Callable[[dict[str, Any]], dict[str, Any]],
    force: bool,
    cache_version: str | None = None,
) -> dict[str, Any]:
    artifact_path = output_dir / f"{artifact_name}.json"
    expected_all = [row.id for row in transcript.utterances]
    if artifact_path.exists() and not force:
        cached = read_json(artifact_path)
        if cached.get("transcript_id") == transcript.transcript_id and (not cache_version or cached.get("contract_version") == cache_version):
            try:
                cached_rows = validate_row_coverage(cached.get("rows"), expected_all, clean)
            except PipelineError:
                # A partial or obsolete artifact is never trusted as a cache.
                pass
            else:
                cached["rows"] = cached_rows
                return cached
    units = _units(transcript, target_size, context_rows)
    rows: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    raw_dir = output_dir / "ai" / artifact_name
    if cache_version:
        raw_dir /= cache_version

    def execute(unit: dict[str, Any], run_id: str) -> list[dict[str, Any]]:
        expected = [row.id for row in unit["target"]]

        def validator(payload: dict[str, Any]) -> list[dict[str, Any]]:
            return validate_row_coverage(payload.get("rows"), expected, clean)

        try:
            values, metadata = call_agy(_prompt(contract, unit), schema, validator, raw_dir / run_id, "call", force)
            calls.append(metadata | {"run_id": run_id, "target_ids": expected})
            return values
        except AGYQuotaExceeded:
            raise
        except PipelineError:
            # Provider safety filters and malformed structured output can be
            # batch-sensitive.  Isolate the exact rows without changing their
            # text or the annotation contract; successful siblings remain cached.
            if len(unit["target"]) <= 1:
                # A nearby long utterance can trigger a provider safety filter
                # even when the one target row is harmless. Retain the target
                # verbatim and first retry with a small local context, then no
                # context. This is strictly a transport/safety fallback, never
                # a different classification prompt or a changed target row.
                target = unit["target"]
                start = target[0].index
                end = target[-1].index + 1
                for context_size in (min(2, context_rows), 0):
                    if context_size >= len(unit.get("before") or []) and context_size >= len(unit.get("after") or []):
                        continue
                    reduced = {
                        "target": target,
                        "before": transcript.utterances[max(0, start - context_size):start],
                        "after": transcript.utterances[end:end + context_size],
                    }
                    try:
                        return execute_direct(reduced, f"{run_id}_context_{context_size}")
                    except PipelineError:
                        continue
                raise
            midpoint = len(unit["target"]) // 2
            parts = [unit["target"][:midpoint], unit["target"][midpoint:]]
            result: list[dict[str, Any]] = []
            for part_index, target in enumerate(parts, start=1):
                start = target[0].index
                end = target[-1].index + 1
                child = {
                    "target": target,
                    "before": transcript.utterances[max(0, start - context_rows):start],
                    "after": transcript.utterances[end:end + context_rows],
                }
                result.extend(execute(child, f"{run_id}_split_{part_index}"))
            return result

    def execute_direct(unit: dict[str, Any], run_id: str) -> list[dict[str, Any]]:
        expected = [row.id for row in unit["target"]]

        def validator(payload: dict[str, Any]) -> list[dict[str, Any]]:
            return validate_row_coverage(payload.get("rows"), expected, clean)

        values, metadata = call_agy(_prompt(contract, unit), schema, validator, raw_dir / run_id, "call", force)
        calls.append(metadata | {"run_id": run_id, "target_ids": expected})
        return values

    for unit in units:
        rows.extend(execute(unit, unit["run_id"]))
    if [row["id"] for row in rows] != expected_all:
        raise PipelineError(f"{artifact_name} does not cover transcript exactly")
    result = {
        "transcript_id": transcript.transcript_id,
        "model": "gemini-3.7-flash-low", "effort": "low",
        "rows": rows, "calls": calls,
    }
    if cache_version:
        result["contract_version"] = cache_version
    write_json(artifact_path, result)
    return result


def translate(transcript: Transcript, output_dir: Path, force: bool = False) -> dict[str, Any]:
    def clean(item: dict[str, Any]) -> dict[str, Any]:
        value = str(item.get("translation_ru") or "").strip()
        if not value:
            raise PipelineError(f"Empty translation for {item.get('id')}")
        return {"id": item["id"], "translation_ru": value}
    return _run_annotator(transcript, output_dir, "translation", TRANSLATION_CONTRACT, TRANSLATION_SCHEMA, 40, 0, clean, force)


def annotate_cta(transcript: Transcript, output_dir: Path, force: bool = False) -> dict[str, Any]:
    def clean(item: dict[str, Any]) -> dict[str, Any]:
        setup = int(item.get("cta_setup", -1))
        delivery = str(item.get("cta_delivery", ""))
        if setup not in {0, 1} or delivery not in {"Да", "Частично", "Нет"}:
            raise PipelineError(f"Invalid CTA annotation for {item.get('id')}")
        return {"id": item["id"], "cta_setup": setup, "cta_delivery": delivery}
    return _run_annotator(
        transcript, output_dir, "cta_annotation", CTA_CONTRACT, CTA_SCHEMA,
        16, 6, clean, force, cache_version=CTA_PROMPT_VERSION,
    )


def annotate_negative(transcript: Transcript, output_dir: Path, force: bool = False) -> dict[str, Any]:
    def clean(item: dict[str, Any]) -> dict[str, Any]:
        value = int(item.get("is_negative", -1))
        if value not in {0, 1}:
            raise PipelineError(f"Invalid negative annotation for {item.get('id')}")
        quote = item.get("negative_quote_ru")
        if not isinstance(quote, str):
            raise PipelineError(f"Invalid negative quote for {item.get('id')}")
        return {"id": item["id"], "is_negative": value, "negative_quote_ru": quote.strip()}
    return _run_annotator(
        transcript, output_dir, "negative_annotation", NEGATIVE_CONTRACT, NEGATIVE_SCHEMA,
        24, 2, clean, force, cache_version=NEGATIVE_PROMPT_VERSION,
    )


def annotate_interaction(transcript: Transcript, output_dir: Path, force: bool = False) -> dict[str, Any]:
    def clean(item: dict[str, Any]) -> dict[str, Any]:
        values = list(dict.fromkeys(item.get("interaction_types") or []))
        if not values or not set(values) <= INTERACTION_TYPES or ("none" in values and len(values) > 1):
            raise PipelineError(f"Invalid interaction annotation for {item.get('id')}")
        return {"id": item["id"], "interaction_types": values}
    return _run_annotator(transcript, output_dir, "interaction_annotation", INTERACTION_CONTRACT, INTERACTION_SCHEMA, 16, 6, clean, force)


def annotate_vip_benefits(transcript: Transcript, output_dir: Path, force: bool = False) -> dict[str, Any]:
    def clean(item: dict[str, Any]) -> dict[str, Any]:
        values = canonicalize_vip_benefits(item.get("vip_benefits") or [])
        return {"id": item["id"], "vip_benefits": values}
    result = _run_annotator(
        transcript, output_dir, "vip_benefits_annotation", VIP_BENEFITS_CONTRACT,
        VIP_BENEFITS_SCHEMA, 24, 6, clean, force, cache_version=VIP_BENEFITS_PROMPT_VERSION,
    )
    # Historical artifacts are normalized through the same registry as newly
    # generated output.  The stored version makes downstream compatibility
    # explicit instead of relying on an untracked set of aliases.
    result["taxonomy_version"] = VIP_BENEFITS_TAXONOMY_VERSION
    write_json(output_dir / "vip_benefits_annotation.json", result)
    return result


def group_setups(transcript: Transcript, cta_rows: list[dict[str, Any]]) -> list[list[Utterance]]:
    by_id = {row.id: row for row in transcript.utterances}
    positives = [by_id[item["id"]] for item in cta_rows if item["cta_setup"] == 1]
    if not positives:
        return []
    events: list[list[Utterance]] = []
    current = [positives[0]]
    gaps = 0
    for candidate in positives[1:]:
        previous = current[-1]
        row_gap = candidate.index - previous.index - 1
        time_gap = candidate.start - previous.end
        if row_gap <= 3 and time_gap <= 60 and gaps < 2:
            current.extend(transcript.utterances[previous.index + 1:candidate.index + 1])
            gaps += int(row_gap > 0)
        else:
            events.append(current)
            current, gaps = [candidate], 0
    events.append(current)
    return events


def group_deliveries(transcript: Transcript, cta_rows: list[dict[str, Any]]) -> list[list[Utterance]]:
    by_id = {row.id: row for row in transcript.utterances}
    positives = [by_id[item["id"]] for item in cta_rows if item["cta_delivery"] in {"Да", "Частично"}]
    if not positives:
        return []
    events: list[list[Utterance]] = []
    current = [positives[0]]
    for candidate in positives[1:]:
        if candidate.index == current[-1].index + 1:
            current.append(candidate)
        else:
            events.append(current)
            current = [candidate]
    events.append(current)
    return events


def _event_text(rows: list[Utterance]) -> str:
    return "\n".join(f"{row.id} {row.timestamp} {row.speaker}: {row.text}" for row in rows)


def deepseek_setup_prompt(rows: list[Utterance], setup_tags: set[str]) -> str:
    return f"""Contract {DS_SETUP_PROMPT_VERSION}. Analyze this already selected CTA setup event. Do not decide whether it is a setup and do not change its boundaries.

Return JSON only in this exact shape:
{{"tags":["education_strategy"],"setup_evidence":{{"row_id":"u0001","quote_es":"...","quote_ru":"..."}}}}

Allowed tags: {sorted(setup_tags)}. Return only tags that are directly supported by the supplied Spanish rows.

Tag definitions:
- audience_question: A viewer question that naturally opens a bridge to the VIP offer: learning or support, the bot or signals, VIP/community access, registration, group resources, extra sessions, or product-related results. Do not use for a generic chat question, a bare indicator-setting question, or a basic trading-control question with no bridge to VIP, the bot, learning, or the community.
- profit_success: An already obtained positive trading outcome: a trade or signal closed in profit, a win, a profitable streak, or a positive result reported for the streamer, bot, or community member. In colloquial Spanish trading speech, elliptical result calls such as "posi", "positiva", "ganada", or "salió positiva" mean that the trade closed positively when the event context concerns a completed trade; classify them as profit_success. Do not use for a forecast, an entry instruction, or a merely positive adjective unrelated to a completed result. When a row only reports a positive result and does not explain a trading principle, use profit_success, not education_strategy.
- giveaway_contest: An announced, ongoing, reminded, or completed contest/giveaway, its participation conditions, prize, winner, or result. Do not use for an unrelated use of words such as gift or winner.
- community_motivation: A concrete positive value of the VIP group/community: a member's positive result, group results, active traders, support, joint sessions, or a positive member testimonial. Do not use for a bare invitation to join, a greeting to a member, or a generic chat mention.
- education_strategy: An explanation of a reusable trading principle: strategy, indicator, pattern, entry logic, chart analysis, risk management, reason for a decision, common mistake, or how to avoid it. Do not use for a short trade command, a plain description of the screen, a greeting, a request for likes, or a completed trade result without explanation.
- bot_generator: The signal bot, signal generator, or AI chart-analysis tool as an offer or benefit: its signals, accuracy, result, use, or access. Do not use for manual analysis, a normal platform indicator, or the isolated word "signal" with no connection to the bot or tool.

Tags may be multi-label only when the event directly supports each tag. Do not infer a tag from adjacent conversation that is absent from this event. If no tag is directly supported, return an empty tags array and an empty setup_evidence object.

Choose exactly one key evidence phrase that directly supports at least one returned tag:
- row_id must be one supplied row;
- quote_es must be copied exactly, case-sensitively, from that row;
- quote_es must contain from 1 to 7 words and directly show the setup reason, not generic nearby commentary.
- quote_ru must be a short faithful Russian translation of exactly quote_es. Use context-aware semantic translation: interpret elliptical wording, omitted nouns, and trading shorthand from the full Setup event while translating only the selected quote. Preserve its domain meaning; do not translate by surface or phonetic similarity and do not introduce an action absent from quote_es. Aim for no more than 7 words.

If tags is non-empty, setup_evidence must be non-empty. If no such phrase exists, return an empty tags array and an empty setup_evidence object. Return no explanations or extra keys.

{_event_text(rows)}"""


def validate_deepseek_setup(payload: dict[str, Any], rows: list[Utterance], setup_tags: set[str]) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"tags", "setup_evidence"}:
        raise PipelineError("DeepSeek setup response must contain only tags and setup_evidence")
    tags = list(dict.fromkeys(payload.get("tags") or []))
    if not set(tags) <= setup_tags:
        raise PipelineError("DeepSeek returned invalid setup tags")
    evidence = payload.get("setup_evidence")
    if evidence == {}:
        if tags:
            raise PipelineError("DeepSeek setup tags require setup evidence")
        return {"tags": tags, "setup_evidence": {}}
    if not isinstance(evidence, dict) or set(evidence) != {"row_id", "quote_es", "quote_ru"}:
        raise PipelineError("DeepSeek setup evidence must be an empty object or row_id + quote_es + quote_ru")
    by_id = {row.id: row for row in rows}
    row_id = str(evidence.get("row_id") or "")
    quote = str(evidence.get("quote_es") or "").strip()
    quote_ru = evidence.get("quote_ru")
    row = by_id.get(row_id)
    if row is None:
        raise PipelineError("DeepSeek setup evidence row_id is outside this setup event")
    if not quote:
        raise PipelineError("DeepSeek setup evidence quote is empty")
    if quote not in row.text:
        raise PipelineError("DeepSeek setup quote is not an exact source substring")
    if not isinstance(quote_ru, str) or not quote_ru.strip():
        raise PipelineError("DeepSeek setup evidence Russian quote is empty")
    return {"tags": tags, "setup_evidence": {"row_id": row_id, "quote_es": quote, "quote_ru": quote_ru.strip()}}


def analyze_deepseek_setup(rows: list[Utterance], setup_tags: set[str], call_dir: Path, force: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    errors: list[str] = []
    for attempt in range(1, 4):
        prompt = deepseek_setup_prompt(rows, setup_tags)
        if errors:
            prompt += "\n\nYour previous response was rejected by deterministic validation: " + errors[-1] + ". Return the complete JSON again with an exact source quote."
        # A prior payload can be cached but rejected locally; each semantic
        # retry must then ask the provider again instead of re-validating the
        # same cached invalid JSON.
        result, metadata = call_hydra(
            prompt, call_dir / f"attempt_{attempt}", "call", force or bool(errors),
            max_attempts=DEEPSEEK_EVENT_TRANSPORT_ATTEMPTS,
            retry_jitter_seconds=DEEPSEEK_EVENT_TRANSPORT_JITTER_SECONDS,
        )
        try:
            return validate_deepseek_setup(result, rows, setup_tags), metadata | {"semantic_attempt": attempt}
        except PipelineError as exc:
            errors.append(str(exc))
            if attempt < 3:
                _sleep_before_semantic_retry(attempt)
    raise PipelineError(f"DeepSeek setup evidence failed validation: {'; '.join(errors)}")


def deepseek_delivery_prompt(rows: list[Utterance]) -> str:
    prompt = f"""Contract {DS_DELIVERY_PROMPT_VERSION}. Analyze this already selected CTA delivery event. Do not decide whether it is a CTA and do not change its boundaries. Read every supplied Spanish row as one complete Delivery event.

Return JSON only in this shape:
{{
  "route_mentions":[{{"element":"...","row_id":"u0001","quote_es":"..."}}],
  "visual_anchors":[{{"row_id":"u0001","quote_es":"...","quote_occurrence_index":1,"related_elements":["..."]}}]
}}

First, extract every route element literally supported anywhere in the event. Allowed route elements and exact definitions:
- tiktok_profile: the viewer is directed to the streamer's profile. "My profile" / "mi perfil" is sufficient; TikTok need not be named.
- profile_link: the viewer is directed to a link in the profile, a pinned profile link, or is told to open/click that link. An instruction that the click opens Linktree also qualifies, because it identifies this route stage. A profile mention alone is not profile_link.
- vip_access: the viewer is explicitly invited to join/get access to the streamer's VIP, community, or joinable group, or is directed to the access/contact option in that join route. "Join my VIP", "join my community", and an instruction to press a named access/contact option such as "VIP contacto directo" or "contacto directo" qualify when the surrounding event establishes that this is the route for joining the streamer's group.
- telegram_destination: Telegram, a Telegram group/channel, Telegram private contact, or a Telegram bot is explicitly identified as the destination of the access route. A generic bot or signal mention without Telegram/access-route context is not enough.
- required_action: a concrete action the viewer must perform with the VIP bot in Telegram, such as writing/sending a message or ID to it, or following its next access instruction. Telegram context may be established anywhere inside this same event. Broker registration, funding, opening the profile, clicking the profile link, or clicking the VIP button do not qualify as required_action by themselves.

For every supported element return exactly one evidence object:
- row_id must identify one of the supplied rows;
- quote_es must be copied exactly, case-sensitively, from that row;
- quote_es should preferably contain no more than 6 words. It may contain up to 16 words only when that full literal span is needed to show both parts of one route relation, such as a link being found in the profile; it must occur exactly once in that row;
- quote_es must itself contain the wording that proves the element; do not use a generic nearby phrase;
- return at most one object per element.

If the shortest proving phrase occurs more than once, extend that exact occurrence with adjacent source words when possible. For example, when "ingresar a mi comunidad" repeats, return a unique exact span such as "para ingresar a mi comunidad es", if that span occurs once in the supplied row. A repeated exact quote remains valid text evidence when no useful unique extension exists.

One phrase can prove more than one element, using one evidence object for each element. For example, "the link in my profile" proves both tiktok_profile and profile_link. Do not require the literal word TikTok. Do not infer Telegram or a Telegram action from generic phrases such as "contact me", "write to me", "start", or "click the link" when Telegram is not established in this event.

Second, select up to two visual_anchors from the entire event. A visual anchor is the exact spoken phrase whose estimated time is most likely to coincide with a useful on-screen demonstration of the CTA route. Compare all candidate phrases before selecting; do not simply take the first two route mentions.

Prefer phrases with concrete contemporaneous screen or device cues, for example: showing a phone; "here/this/that" while directing attention; click/press/open instructions; a named button or menu item; a link visibly described as bold; three dots; opening in a browser; a Telegram bot, group, or button being shown. Prefer two anchors likely to represent different useful screens. A generic invitation or "link in my profile" is weaker when a later row contains concrete interface instructions. If only one useful location exists, return one. If route_mentions is not empty, return at least one visual anchor.

For every visual anchor:
- row_id must identify one supplied row;
- quote_es must be an exact, case-sensitive substring of that row; prefer a unique short phrase, but up to 32 words is allowed when the complete navigation instruction is needed to identify the promising moment;
- quote_occurrence_index is the 1-based order of the intended exact quote_es occurrence inside that row. Return 1 for a unique quote. When quote_es repeats, use surrounding words and the intended on-screen moment to choose the correct occurrence number;
- related_elements contains only route elements returned in route_mentions that are directly associated with this moment; it may be empty when the quote is a useful interface/navigation cue such as "three dots and open in browser" rather than textual proof of a route element;
- do not return two anchors with the same row_id and quote_es;
- order visual_anchors from most to least promising.

Return empty arrays when no route element is supported. Return no explanations and no extra keys.

{_event_text(rows)}"""
    # DeepSeek Delivery is an extractive task with an exact-substring contract.
    # The full, identical contract + source is intentionally repeated.  A
    # controlled 20-event benchmark showed 20/20 valid events and eliminated
    # the recurring `al` -> `el` quote mutation, at a known token-cost premium.
    return prompt + "\n\n=== THE COMPLETE CONTRACT AND SOURCE ARE REPEATED VERBATIM ===\n\n" + prompt


def _source_quote_anchor(row: Utterance, quote: str, *, label: str) -> tuple[int, int, str, int]:
    """Return a deterministic source anchor for an exact model-supplied quote.

    Exact source text is the safety invariant.  A short phrase may legitimately
    occur more than once in one Fireflies utterance, however.  Treating that
    ordinary repetition as a fatal model error discarded otherwise valid whole
    reports.  In that case we retain the exact quote and use its first source
    occurrence, recording the choice for auditability.  Metrics do not depend
    on a character-level anchor; it is used only for evidence and frame lookup.
    """
    starts = exact_substring_starts(row.text, quote)
    if not starts:
        raise PipelineError(f"DeepSeek {label} is not an exact substring for {row.id}: {quote!r}")
    start = starts[0]
    occurrences = len(starts)
    method = "character_ratio" if occurrences == 1 else "first_matching_occurrence"
    return start, start + len(quote), method, occurrences


def _visual_quote_anchor(
    row: Utterance,
    quote: str,
    occurrence_index: Any,
    *,
    allow_fallback: bool,
) -> dict[str, Any]:
    """Resolve one visual frame location without weakening text evidence.

    A repeated literal quote proves the text route, but it needs a selected
    occurrence before it can safely steer video sampling.  The normal model
    contract supplies that 1-based occurrence index.  The bounded fallback is
    intentionally used only after semantic retries: it occupies the existing
    second frame slot with another exact occurrence instead of creating more
    visual tasks.
    """
    starts = exact_substring_starts(row.text, quote)
    if not starts:
        raise PipelineError(f"DeepSeek visual anchor is not an exact substring for {row.id}: {quote!r}")
    count = len(starts)
    if occurrence_index is None and count == 1:
        selected_index = 1
        resolution = "unique_implicit_index"
        fallback_index: int | None = None
    elif isinstance(occurrence_index, int) and not isinstance(occurrence_index, bool) and 1 <= occurrence_index <= count:
        selected_index = occurrence_index
        resolution = "unique_model_index" if count == 1 else "model_occurrence_index"
        fallback_index = None
    elif allow_fallback and count >= 2:
        selected_index = 1
        fallback_index = 2
        resolution = "fallback_first_two_occurrences"
    else:
        expected = f"1..{count}"
        raise DeepSeekVisualAnchorResolutionError(
            f"DeepSeek visual anchor occurrence index must be {expected} for {row.id}: {quote!r}"
        )
    start = starts[selected_index - 1]
    fallback_start = starts[fallback_index - 1] if fallback_index is not None else None
    return {
        "quote_char_start": start,
        "quote_char_end": start + len(quote),
        "quote_occurrence_index": selected_index,
        "quote_occurrence_count": count,
        "anchor_method": resolution,
        "fallback_quote_char_start": fallback_start,
        "fallback_quote_occurrence_index": fallback_index,
    }


def validate_deepseek_route_mentions(
    payload: dict[str, Any],
    rows: list[Utterance],
    *,
    allow_visual_anchor_fallback: bool = False,
) -> dict[str, Any]:
    raw_mentions = payload.get("route_mentions")
    if not isinstance(raw_mentions, list):
        raise PipelineError("DeepSeek delivery response has no route_mentions array")
    by_id = {row.id: row for row in rows}
    mentions: list[dict[str, Any]] = []
    seen: set[str] = set()
    event_text_normalized = " ".join(row.text for row in rows).casefold()
    telegram_context = "telegram" in event_text_normalized
    profile_context = "perfil" in event_text_normalized
    for mention in raw_mentions:
        if not isinstance(mention, dict):
            raise PipelineError("DeepSeek delivery route mention is not an object")
        element = str(mention.get("element") or "")
        row_id = str(mention.get("row_id") or "")
        quote = str(mention.get("quote_es") or "").strip()
        row = by_id.get(row_id)
        if element in seen:
            continue
        if element in {"telegram_destination", "required_action"} and not telegram_context:
            continue
        words = re.findall(r"\w+(?:[-'’]\w+)*", quote, flags=re.UNICODE)
        if element not in ROUTE_ELEMENTS or row is None or not quote or not 1 <= len(words) <= 16:
            raise PipelineError(f"Invalid DeepSeek route mention: {element!r} {row_id!r} {quote!r}")
        quote_start, quote_end, anchor_method, occurrence_count = _source_quote_anchor(
            row, quote, label="quote"
        )
        if element == "profile_link":
            normalized = quote.casefold()
            has_profile_link = ("perfil" in normalized and ("link" in normalized or "enlace" in normalized))
            has_linktree = "linktree" in normalized or "linktream" in normalized
            has_event_link = profile_context and ("link" in normalized or "enlace" in normalized)
            if not (has_profile_link or has_linktree or has_event_link):
                continue
        ratio = quote_start / max(len(row.text), 1)
        anchor = row.start + ratio * max(row.end - row.start, 0.0)
        mentions.append({
            "element": element, "row_id": row_id, "quote_es": quote,
            "quote_char_start": quote_start, "quote_char_end": quote_end,
            "anchor_ratio": round(ratio, 6), "anchor_seconds": round(anchor, 3),
            "anchor_method": anchor_method,
            "quote_occurrence_count": occurrence_count,
        })
        seen.add(element)
    raw_anchors = payload.get("visual_anchors")
    if not isinstance(raw_anchors, list) or len(raw_anchors) > 2:
        raise PipelineError("DeepSeek delivery response must contain at most two visual_anchors")
    route = [mention["element"] for mention in mentions]
    anchors: list[dict[str, Any]] = []
    seen_anchors: set[tuple[str, str]] = set()
    for rank, raw in enumerate(raw_anchors, start=1):
        if not isinstance(raw, dict):
            raise PipelineError("DeepSeek visual anchor is not an object")
        row_id = str(raw.get("row_id") or "")
        quote = str(raw.get("quote_es") or "").strip()
        occurrence_index = raw.get("quote_occurrence_index")
        row = by_id.get(row_id)
        related = [item for item in dict.fromkeys(raw.get("related_elements") or []) if item in route]
        words = re.findall(r"\w+(?:[-'’]\w+)*", quote, flags=re.UNICODE)
        if row is None or not quote or not 1 <= len(words) <= 32:
            raise PipelineError(f"Invalid DeepSeek visual anchor: {row_id!r} {quote!r}")
        resolved_anchor = _visual_quote_anchor(
            row, quote, occurrence_index,
            allow_fallback=allow_visual_anchor_fallback,
        )
        key = (row_id, quote)
        if key in seen_anchors:
            raise PipelineError(f"Duplicate DeepSeek visual anchor: {row_id} {quote!r}")
        quote_start = int(resolved_anchor["quote_char_start"])
        quote_end = int(resolved_anchor["quote_char_end"])
        ratio = quote_start / max(len(row.text), 1)
        fallback_start = resolved_anchor["fallback_quote_char_start"]
        fallback_ratio = (
            float(fallback_start) / max(len(row.text), 1)
            if fallback_start is not None else None
        )
        anchors.append({
            "selection_rank": rank,
            "row_id": row_id,
            "quote_es": quote,
            "related_elements": related,
            "quote_char_start": quote_start,
            "quote_char_end": quote_end,
            "anchor_ratio": round(ratio, 6),
            "anchor_seconds": round(row.start + ratio * max(row.end - row.start, 0.0), 3),
            "anchor_method": resolved_anchor["anchor_method"],
            "quote_occurrence_index": resolved_anchor["quote_occurrence_index"],
            "quote_occurrence_count": resolved_anchor["quote_occurrence_count"],
            "fallback_quote_char_start": fallback_start,
            "fallback_quote_occurrence_index": resolved_anchor["fallback_quote_occurrence_index"],
            "fallback_anchor_seconds": (
                round(row.start + fallback_ratio * max(row.end - row.start, 0.0), 3)
                if fallback_ratio is not None else None
            ),
        })
        seen_anchors.add(key)
    if route and not anchors:
        raise PipelineError("DeepSeek found route elements but returned no visual anchor")
    if not route and anchors:
        anchors = []
    return {"route": route, "route_mentions": mentions, "visual_anchors": anchors}


def analyze_deepseek_delivery(rows: list[Utterance], call_dir: Path, force: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    def validate(payload: dict[str, Any]) -> dict[str, Any]:
        return validate_deepseek_route_mentions(payload, rows)

    def validation_feedback(error: str) -> str:
        row_ids = set(re.findall(r"\bu\d+\b", error))
        cited_rows = [row for row in rows if row.id in row_ids]
        if not cited_rows:
            cited_rows = rows
        source = "\n".join(
            f'{row.id}: {json.dumps(row.text, ensure_ascii=False)}'
            for row in cited_rows
        )
        return (
            f"{error}\n"
            "The exact source row text is reproduced below. Copy quote_es directly from it; "
            "do not correct grammar, articles, prepositions, capitalization, accents, or punctuation.\n"
            f"{source}"
        )

    errors: list[str] = []
    for attempt in range(1, 4):
        prompt = deepseek_delivery_prompt(rows)
        if errors:
            prompt += (
                "\n\nYour previous response was rejected by deterministic validation: "
                + validation_feedback(errors[-1])
                + "\nReturn the complete JSON again. Correct the cited evidence while preserving the rules: "
                  "exact substring, preferably at most 6 and never more than 16 words. "
                  "For every visual_anchor return quote_occurrence_index: the 1-based occurrence of quote_es in its row. "
                  "Return both complete arrays: route_mentions and up to two ranked visual_anchors."
            )
        result, metadata = call_hydra(
            prompt, call_dir / f"attempt_{attempt}", "call", force,
            cache_contract_version=DS_DELIVERY_PROMPT_VERSION,
            cache_validator=validate,
            max_attempts=DEEPSEEK_EVENT_TRANSPORT_ATTEMPTS,
            retry_jitter_seconds=DEEPSEEK_EVENT_TRANSPORT_JITTER_SECONDS,
        )
        try:
            validated = validate(result)
            metadata_path = call_dir / f"attempt_{attempt}" / "call.metadata.json"
            persisted_metadata = read_json(metadata_path)
            persisted_metadata.update({
                "response_state": "validated",
                "semantic_attempt": attempt,
            })
            write_json(metadata_path, persisted_metadata)
            write_json(call_dir / f"attempt_{attempt}" / "call.validation.json", {
                "valid": True,
            })
            return validated, metadata | {
                "response_state": "validated",
                "semantic_attempt": attempt,
            }
        except PipelineError as exc:
            errors.append(str(exc))
            metadata_path = call_dir / f"attempt_{attempt}" / "call.metadata.json"
            persisted_metadata = read_json(metadata_path)
            if attempt == 3 and isinstance(exc, DeepSeekVisualAnchorResolutionError):
                # Textual CTA evidence is already exact.  Do not discard the
                # entire report merely because the model could not identify
                # which repeated phrase should steer a visual frame.  The
                # fallback uses only the existing second frame slot.
                validated = validate_deepseek_route_mentions(
                    result, rows, allow_visual_anchor_fallback=True,
                )
                persisted_metadata.update({
                    "response_state": "validated_with_visual_anchor_fallback",
                    "semantic_attempt": attempt,
                    "validation_error": str(exc),
                })
                write_json(metadata_path, persisted_metadata)
                write_json(call_dir / f"attempt_{attempt}" / "call.validation.json", {
                    "valid": True,
                    "visual_anchor_fallback": True,
                    "previous_error": str(exc),
                })
                return validated, metadata | {
                    "response_state": "validated_with_visual_anchor_fallback",
                    "semantic_attempt": attempt,
                    "visual_anchor_fallback": True,
                }
            persisted_metadata.update({
                "response_state": "validation_rejected",
                "semantic_attempt": attempt,
                "validation_error": str(exc),
            })
            write_json(metadata_path, persisted_metadata)
            write_json(call_dir / f"attempt_{attempt}" / "call.validation.json", {
                "valid": False,
                "error": str(exc),
            })
            if attempt < 3:
                _sleep_before_semantic_retry(attempt)
    raise PipelineError(f"DeepSeek delivery evidence failed validation: {'; '.join(errors)}")




def analyze_events(transcript: Transcript, cta: dict[str, Any], output_dir: Path, force: bool = False) -> dict[str, Any]:
    setups = group_setups(transcript, cta["rows"])
    deliveries = group_deliveries(transcript, cta["rows"])
    call_dir = output_dir / "ai" / "deepseek_events"
    setup_tags = {"audience_question", "profit_success", "giveaway_contest", "community_motivation", "education_strategy", "bot_generator"}

    def analyze_setup(index: int, rows: list[Utterance]) -> tuple[str, int, dict[str, Any]]:
        event_id = f"S_{index:03d}"
        result, _ = analyze_deepseek_setup(
            rows, setup_tags, call_dir / DS_SETUP_PROMPT_VERSION / event_id, force,
        )
        return "setup", index, {
            "id": event_id, "rows": [row.id for row in rows],
            "tags": result["tags"], "setup_evidence": result["setup_evidence"],
        }

    def analyze_delivery(index: int, rows: list[Utterance]) -> tuple[str, int, dict[str, Any]]:
        event_id = f"D_{index:03d}"
        result, _ = analyze_deepseek_delivery(
            rows, call_dir / DS_DELIVERY_PROMPT_VERSION / event_id, force,
        )
        route = result["route"]
        return "delivery", index, {
            "id": event_id, "rows": [row.id for row in rows],
            "route": route, "route_mentions": result["route_mentions"],
            "visual_anchors": result["visual_anchors"],
            "verdict": "Полный" if len(route) >= 4 else "Частичный",
        }

    completed: dict[str, list[tuple[int, dict[str, Any]]]] = {
        "setup": [], "delivery": [],
    }
    futures = []
    with ThreadPoolExecutor(max_workers=DEEPSEEK_EVENT_CONCURRENCY) as executor:
        futures.extend(
            executor.submit(analyze_setup, index, rows)
            for index, rows in enumerate(setups, start=1)
        )
        futures.extend(
            executor.submit(analyze_delivery, index, rows)
            for index, rows in enumerate(deliveries, start=1)
        )
        try:
            for future in as_completed(futures):
                kind, index, event = future.result()
                completed[kind].append((index, event))
        except BaseException:
            for future in futures:
                future.cancel()
            raise

    setup_results = [event for _, event in sorted(completed["setup"])]
    delivery_results = [event for _, event in sorted(completed["delivery"])]

    result = {"transcript_id": transcript.transcript_id, "setups": setup_results, "deliveries": delivery_results}
    write_json(output_dir / "setups_deliveries.json", result)
    return result


def run_agy_analyses(transcript: Transcript, output_dir: Path, force: bool = False) -> dict[str, dict[str, Any]]:
    tasks = {
        "translation": translate,
        "cta": annotate_cta,
        "negative": annotate_negative,
        "interaction": annotate_interaction,
        "vip_benefits": annotate_vip_benefits,
    }
    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="agy-stage") as pool:
        futures = {pool.submit(function, transcript, output_dir, force): name for name, function in tasks.items()}
        for future in as_completed(futures):
            name = futures[future]
            results[name] = future.result()
    return results
