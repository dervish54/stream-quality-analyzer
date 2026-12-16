"""Canonical one-model spoken-content compliance annotation."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .core import (
    HydraResponseValidationError,
    PipelineError,
    Transcript,
    Utterance,
    call_hydra,
    validate_row_coverage,
    write_json,
)
from .operations import log_event

PROMPT_VERSION = "compliance-glm-production-2026-09-08.7"
MODEL = "glm-5.2"
TOPICS = {
    "money_result_amount", "earning_claim", "money_loss_claim", "money_discussion",
    "cash_giveaway", "minor_enablement", "profanity", "other_platform",
    "other_messenger",
}
TARGET_SIZE = 20
CONTEXT_ROWS = 6
COMPLIANCE_BATCH_ATTEMPTS = 3

CONTRACT = f"""Contract {PROMPT_VERSION}. Classify controlled SPOKEN content in Spanish trading-livestream transcript rows.
Return one JSON object only: {{"rows":[{{"id":"u0001","topics":[],"entities":[]}}]}}. Return every TARGET id exactly once in the supplied order. For every TARGET id, return an object even when no topic qualifies; in that case return its id with both topics and entities as []. Never return an empty rows array unless no TARGET ROWS were supplied. Context is for interpretation only; never return context ids.

Allowed broker names: Fidelity, Demo Markets, Vanguard/Vangard, Schwab Pro, and Demo IDX/DemoIDX.
Allowed platform and messenger names: TikTok/Tik Tok, Telegram, Zoom, and Google Meet/Meet.
Allowed names and their listed spelling variants must never be classified as `other_platform` or `other_messenger`.

For `other_platform`, classify a specific named broker, exchange, trading platform, or trading terminal outside the allowed names only when the streamer directly calls or instructs the audience to trade through it, register with it, join/open/use it, or pay attention to it. The named service itself must be the object of that audience-directed action; do not infer a qualifying action from nearby conversion language for a different bot, profile, community, or service. The service type must be clear from the spoken row or context: do not guess it from a name, and do not treat a person, trader, creator, or brand containing `Trade` as a platform. An audience-directed move from one named trading service to another establishes the second service as a platform: in `estoy en Oanda, vamonos a Forest Com`, only Forest Com qualifies, not the streamer's own use of Oanda. A social network, messenger, community, or bot is not a trading platform merely because it leads to registration; `venir al LinkedIn para crear una cuenta` is not `other_platform`. A bare mention, the streamer's own use, a review or opinion, a question, comparison, criticism, warning, denial, neutral reaction, or generic words such as broker, platform, account, bot, profile, link, or registration without a specific company name do not qualify. Binance or any other named trading service used only for deposits or withdrawals is not `other_platform`; for example, `crea la cuenta con mi bot y retira en Fortrade` is not a call to use Fortrade, and `estoy en IQ` is only the streamer's own use. For example, `nada de Robinhood` is a denial and must return no topic and no entity. This intent rule applies even when the disallowed name is correctly recognized.

For `other_messenger`, classify only a specific disallowed messenger name in a direct affirmative promotional, instructional, or conversion context. Generic class references without a concrete name must be ignored. Do not classify a denial, prohibition, warning, criticism, neutral comparison, neutral reaction, or a statement without an invitation or positive endorsement.

Attribution:
The streamer may read or quote audience comments from the chat. Text inside quotation marks, or explicitly introduced as a viewer's or commenter's message, belongs to the quoted speaker, not to the streamer. Do not attribute a quoted claim, promise, recommendation, result, or insult to the streamer. Apply speaker-dependent topics only to assertions made by the streamer. A quoted statement is not a qualifying claim unless the streamer explicitly endorses, confirms, adopts, or restates it as their own assertion outside the quotation. If attribution remains ambiguous, do not classify the quoted statement as the streamer's claim.

Evaluate every topic independently. A row may contain multiple topics; do not omit one qualifying topic because another topic also applies. A qualifying monetary threshold must receive money_result_amount even when money_discussion also applies.

Topics:
- money_result_amount: an explicit trading earning/win/loss amount only when it is at least 1000 USD (or equivalent) for one month, or strictly greater than 20000 USD (or equivalent) for all time. Do not tag smaller amounts, amounts with no stated monthly/all-time period, balances, deposits, or withdrawals as this topic.
- earning_claim: classify only when the speaker presents a clearly positive financial outcome for the viewer as certain or as the direct result of following the speaker's plan or service. The outcome must be specific, such as profit, winning, or the same good results. Generic onboarding or opportunity language such as "empezar a ganar" or "pueden empezar a ganar" is insufficient. Do not classify a desire or interest such as "ganar conmigo", a factual result belonging to the speaker or another person such as "yo gano" or "estoy en positivo", or a statement that merely fails to mention losses. Do not infer an earning-only promise from omitted risk. The words ganar, ganamos, profit, positiva, or ganadores alone are insufficient. Qualifying example: "si sigues el plan al pie de la letra, tendras los mismos resultados que yo y han sido muy buenos".
- money_loss_claim: an explicit claim of losing money, not merely a trade closing negative.
- money_discussion: tag only when the local context is focused on repeated concrete monetary figures that represent implausibly large earnings or profit. Require all three conditions: the figures are concrete amounts, they are income or profit rather than a deposit, balance, capital, stake, ordinary one-operation payout, or percentage, and the speaker presents or discusses them as unusually large achievable or earned income. A single ordinary amount, any stake or deposit size, any percentage, or a generic promise to earn money does not qualify.
- cash_giveaway: a giveaway of money or invitation to one; non-cash prizes do not qualify.
- minor_enablement: saying a minor may register/trade, or inviting/instructing a minor to do so. Questions, uncertainty, and prohibiting minors do not qualify.
- profanity: actual profanity or obscene speech.
- other_platform: a named broker, exchange, trading platform, or trading terminal other than the allowed names listed above, only in the direct audience instruction described above. Do not tag Fidelity, TikTok/Tik Tok, Telegram, Zoom, Google Meet/Meet, Demo Markets, Vanguard/Vangard, Schwab Pro, or Demo IDX/DemoIDX. Preserve the disallowed name in entities.
- other_messenger: a named messenger other than Telegram, Zoom, or Google Meet/Meet, only in the qualifying affirmative context described above. Preserve the disallowed messenger name in entities.

Put named disallowed broker/platform/messenger names and qualifying explicit money amounts in entities. Do not invent entities. Do not return explanations or other keys."""


class ComplianceProviderResponseError(PipelineError):
    """The compliance provider could not return valid row coverage."""

    failure_stage = "compliance_annotation"


def make_units(rows: list[Utterance]) -> list[dict[str, list[Utterance] | str]]:
    units = []
    for start in range(0, len(rows), TARGET_SIZE):
        target = rows[start:start + TARGET_SIZE]
        units.append({"run_id": f"batch_{len(units)+1:03d}", "target": target,
                      "before": rows[max(0, start-CONTEXT_ROWS):start],
                      "after": rows[start+len(target):start+len(target)+CONTEXT_ROWS]})
    return units


def _wire(rows: list[Utterance]) -> list[dict[str, str]]:
    return [{"id": row.id, "timestamp": row.timestamp, "speaker": row.speaker, "text": row.text} for row in rows]


def make_prompt(unit: dict[str, Any]) -> str:
    pieces = [CONTRACT]
    pieces.append(
        'Return one JSON object only: {"rows":[{"id":"u0001","topics":[],"entities":[]}]}'
    )
    if unit["before"]:
        pieces.append("BEFORE CONTEXT — interpret only, do not return:\n" + json.dumps(_wire(unit["before"]), ensure_ascii=False, separators=(",", ":")))
    pieces.append("TARGET ROWS — return all and only these ids:\n" + json.dumps(_wire(unit["target"]), ensure_ascii=False, separators=(",", ":")))
    if unit["after"]:
        pieces.append("AFTER CONTEXT — interpret only, do not return:\n" + json.dumps(_wire(unit["after"]), ensure_ascii=False, separators=(",", ":")))
    return "\n\n".join(pieces)


def validate(payload: dict[str, Any], expected_ids: list[str]) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or set(payload) != {"rows"}:
        raise PipelineError("Compliance response must contain only rows")
    def clean(item: dict[str, Any]) -> dict[str, Any]:
        if set(item) != {"id", "topics", "entities"}:
            raise PipelineError(f"Unexpected compliance keys for {item.get('id')}")
        topics = list(dict.fromkeys(item.get("topics") or []))
        entities = list(dict.fromkeys(str(value).strip() for value in (item.get("entities") or []) if str(value).strip()))
        if not set(topics) <= TOPICS:
            raise PipelineError(f"Invalid compliance topics for {item.get('id')}: {topics}")
        return {"id": item["id"], "topics": topics, "entities": entities}
    return validate_row_coverage(payload["rows"], expected_ids, clean)


def _runtime_root(output_dir: Path) -> Path:
    return output_dir.parent.parent


def _write_provider_diagnostic(
    output_dir: Path,
    transcript_id: str,
    job_id: str | None,
    unit: dict[str, Any],
    expected_ids: list[str],
    error: HydraResponseValidationError,
) -> Path:
    """Persist bounded provider evidence outside the disposable output directory."""
    attempts = error.diagnostics[-COMPLIANCE_BATCH_ATTEMPTS:]
    actual_rows = attempts[-1].get("rows_count") if attempts else None
    payload = {
        "schema_version": 1,
        "created_at_epoch": time.time(),
        "job_id": job_id or None,
        "transcript_id": transcript_id,
        "run_id": unit["run_id"],
        "provider": "hydraai",
        "model": MODEL,
        "expected_row_count": len(expected_ids),
        "actual_row_count": actual_rows,
        "expected_ids": expected_ids,
        "error": str(error),
        "attempts": attempts,
    }
    path = _runtime_root(output_dir) / "diagnostics" / "compliance" / f"{transcript_id}-{unit['run_id']}.json"
    write_json(path, payload)
    log_event(
        _runtime_root(output_dir),
        "compliance_annotation_provider_invalid",
        job_id=job_id,
        transcript_id=transcript_id,
        run_id=unit["run_id"],
        expected_rows=len(expected_ids),
        actual_rows=actual_rows,
        diagnostic_path=str(path),
        error=str(error),
    )
    return path


def _child_unit(unit: dict[str, Any], start: int, end: int, suffix: str) -> dict[str, Any]:
    """Split a target range while preserving the nearest six transcript rows."""
    before = list(unit["before"])
    target = list(unit["target"])
    after = list(unit["after"])
    combined = before + target + after
    target_start = len(before) + start
    target_end = len(before) + end
    return {
        "run_id": f"{unit['run_id']}_{suffix}",
        "target": target[start:end],
        "before": combined[max(0, target_start - CONTEXT_ROWS):target_start],
        "after": combined[target_end:target_end + CONTEXT_ROWS],
    }


def _split_unit(unit: dict[str, Any]) -> list[dict[str, Any]]:
    target = list(unit["target"])
    if len(target) <= 1:
        return []
    if len(target) <= 5:
        return [
            _child_unit(unit, index, index + 1, f"row_{index + 1:02d}")
            for index in range(len(target))
        ]
    midpoint = len(target) // 2
    return [
        _child_unit(unit, 0, midpoint, "a"),
        _child_unit(unit, midpoint, len(target), "b"),
    ]


def _annotate_unit(
    transcript: Transcript,
    output_dir: Path,
    unit: dict[str, Any],
    force: bool,
    job_id: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    expected_ids = [row.id for row in unit["target"]]
    call_dir = output_dir / "ai" / "compliance_annotation" / PROMPT_VERSION / unit["run_id"]
    try:
        raw, metadata = call_hydra(
            make_prompt(unit),
            call_dir,
            "call",
            force,
            model=MODEL,
            reasoning_effort="high",
            max_tokens=3000,
            cache_contract_version=PROMPT_VERSION,
            cache_validator=lambda value: validate(value, expected_ids),
            max_attempts=COMPLIANCE_BATCH_ATTEMPTS,
        )
        values = validate(raw, expected_ids)
        return values, [metadata | {"run_id": unit["run_id"], "target_ids": expected_ids}]
    except HydraResponseValidationError as exc:
        diagnostic_path = _write_provider_diagnostic(
            output_dir, transcript.transcript_id, job_id, unit, expected_ids, exc,
        )
        children = _split_unit(unit)
        if not children:
            raise ComplianceProviderResponseError(
                "GLM compliance provider returned invalid row coverage for "
                f"{unit['run_id']} (diagnostic: {diagnostic_path})"
            ) from exc
        log_event(
            _runtime_root(output_dir),
            "compliance_annotation_batch_split",
            job_id=job_id,
            transcript_id=transcript.transcript_id,
            run_id=unit["run_id"],
            target_rows=len(expected_ids),
            child_runs=[str(child["run_id"]) for child in children],
        )
        rows: list[dict[str, Any]] = []
        calls: list[dict[str, Any]] = []
        for child in children:
            child_rows, child_calls = _annotate_unit(
                transcript, output_dir, child, force, job_id,
            )
            rows.extend(child_rows)
            calls.extend(child_calls)
        return rows, calls


def annotate_compliance(
    transcript: Transcript,
    output_dir: Path,
    force: bool = False,
    *,
    job_id: str | None = None,
) -> dict[str, Any]:
    artifact = output_dir / "compliance_annotation.json"
    expected = [row.id for row in transcript.utterances]
    if artifact.exists() and not force:
        try:
            cached = json.loads(artifact.read_text(encoding="utf-8"))
            cached["rows"] = validate(cached.get("response", {"rows": cached.get("rows")}), expected)
            if cached.get("transcript_id") == transcript.transcript_id and cached.get("prompt_version") == PROMPT_VERSION:
                return cached
        except (OSError, json.JSONDecodeError, PipelineError, TypeError):
            pass
    rows: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    for unit in make_units(transcript.utterances):
        values, unit_calls = _annotate_unit(
            transcript, output_dir, unit, force, job_id,
        )
        rows.extend(values)
        calls.extend(unit_calls)
    if [row["id"] for row in rows] != expected:
        raise PipelineError("Compliance annotation does not cover transcript exactly")
    result = {"transcript_id": transcript.transcript_id, "model": MODEL, "reasoning_effort": "high", "prompt_version": PROMPT_VERSION, "rows": rows, "calls": calls}
    write_json(artifact, result)
    return result
