"""Targeted, evidence-oriented VLM sampling for CTA route demonstrations.

This module deliberately separates three concerns:

* DeepSeek selects up to two promising visual anchors inside a delivery event;
* deterministic code chooses up to two video timestamps for each anchor;
* a VLM describes visible facts in the extracted frame without being told which
  CTA stage the planner expected.

It does not decide whether a CTA is good, whether a route is complete, or
whether something is a policy violation.  Those are downstream aggregation
tasks.  The module is not wired into the canonical pipeline until a production
VLM is selected; it can already be invoked as a standalone stage or used by
the pipeline at that point.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import random
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from PIL import Image

from .agy_accounts import run_agy
from .core import (
    PipelineError, Transcript, Utterance, exact_substring_starts, get_secret,
    parse_agy_output, read_json, strip_fences, write_json,
)
from .runtime import curl_command, ffmpeg_command


VISUAL_CTA_PROMPT_VERSION = "visual-cta-inventory-2026-08-30.1"
MAX_FRAME_WIDTH = 540
MAX_FRAME_HEIGHT = 1080
MAX_FRAME_BYTES = 220 * 1024
SHIFT_SECONDS = 2.0
VLM_TECHNICAL_ATTEMPTS = 3
VLM_TECHNICAL_RETRY_BASE_SECONDS = 3.0
VLM_TECHNICAL_RETRY_MAX_SECONDS = 30.0
VLM_TECHNICAL_JITTER_SECONDS = 1.5

# These values are visual facts.  They intentionally differ from the text-only
# route aliases used by DeepSeek: for example, a Telegram bot can be visible
# even where a speaker has not verbally established a Telegram destination.
# A single, closed visual vocabulary.  Related facts intentionally coexist in
# one list: for example, a phone can show a link hub and a VIP button.
VISIBLE_ELEMENTS = {
    "second_device", "balance_or_wallet", "broker_trade_history",
    "tiktok_profile", "profile_link", "link_hub", "browser_menu", "open_in_browser_instruction",
    "open_in_browser_option", "community_page",
    "telegram_community", "telegram_contact", "telegram_bot", "signal_bot",
    "vip_access",
}

# The ranks are only a deterministic navigation aid for the single permitted
# +/- 2 s retry.  They are not a definition of a complete visual path.
VISUAL_STAGE_RANK = {
    "tiktok_profile": 10,
    "profile_link": 20,
    "link_hub": 30,
    "browser_menu": 40,
    "open_in_browser_instruction": 45,
    "open_in_browser_option": 50,
    "community_page": 70,
    "telegram_community": 80,
    "telegram_contact": 80,
    "telegram_bot": 80,
    "vip_access": 90,
}
TEXT_STAGE_RANK = {
    "tiktok_profile": 10,
    "profile_link": 20,
    "vip_access": 90,
    "telegram_destination": 80,
    # An action in Telegram has no visual equivalent on its own.  It may still
    # be sampled as contextual evidence, but it never directs a retry.
    "required_action": None,
}

VISUAL_CTA_PROMPT = f"""Visual inventory of one livestream frame.

Return exactly this JSON object:
{{
  "visible_elements": [],
  "trading_platforms": []
}}

`visible_elements` is a list of labels from this vocabulary. Several labels may describe the same screen.

- `second_device`: a separate physical smartphone or tablet is visible in the frame.
- `tiktok_profile`: a TikTok profile or its video/LIVE grid is open; a profile header, handle, avatar, video grid, or a `LIVE` tile within that profile view is visible.
- `profile_link`: a bio link is visible on an open TikTok profile.
- `link_hub`: a page with multiple links or buttons is open, such as Linktree.
- `browser_menu`: a three-dot menu control is visible in an in-app browser, or that menu is open.
- `open_in_browser_instruction`: a TikTok in-app web view says that the link must be opened or copied in a browser, for example “Abre este enlace en el navegador” or “TikTok no puede abrir esta página directamente”. This is the intermediate screen where the viewer uses the three-dot menu; the menu itself need not be open.
- `open_in_browser_option`: an open menu shows “Open in browser” or “Abrir en navegador”.
- `community_page`: a community page is open.
- `vip_access`: visible text or a button offers VIP access.
- `telegram_community`: Telegram is open and a group or channel feed is visible.
- `telegram_contact`: Telegram is open and a private one-to-one conversation is visible.
- `telegram_bot`: Telegram is open and a bot chat, bot identity, bot buttons, or automated bot messages are visible.
- `signal_bot`: a separate physical smartphone or tablet displays a structured trading-signal feed. It may be a Telegram bot, channel, group, or a standalone signal card; bot identity is not required. Mark it when either (a) `SEÑAL`, `SEÑAL IA`, or `SIGNAL` appears together with a direction or action such as `CALL`, `PUT`, `SUBE`, `BAJA`, `COMPRA`, `VENTA`, `ARRIBA`, or `ABAJO`; or (b) an asset/pair appears together with a direction and an entry, expiry, duration, or scheduled time. `ENTRADA`, `EXPIRA`, `DURACIÓN`, `ZONA HORARIA`, an asset/pair, date, or time are supporting evidence. `signal_bot` does not imply `telegram_bot`: a Telegram channel or group can display signals.
- `balance_or_wallet`: an account balance, wallet, or a monetary amount belonging to a balance or wallet is visible.
- `broker_trade_history`: a list or history of completed/past trades is visible inside a recognizable broker interface. Do not use this label for a Telegram message, a chat, a spoken recap, a chart, or a currently open trade.

`trading_platforms` contains names of visually recognizable trading platforms, for example `Fidelity`, `Vanguard`, or `E*TRADE`.

Examples:
{{"visible_elements":["second_device","link_hub","vip_access"],"trading_platforms":[]}}
{{"visible_elements":["second_device","telegram_bot","signal_bot"],"trading_platforms":[]}}
{{"visible_elements":["balance_or_wallet"],"trading_platforms":["Fidelity"]}}
{{"visible_elements":["broker_trade_history"],"trading_platforms":["Fidelity"]}}
"""


@dataclass(frozen=True)
class VisualCTATask:
    """A single image-analysis location, possibly proving several text stages."""

    task_id: str
    delivery_id: str
    row_id: str
    anchor_seconds: float
    expected_text_elements: tuple[str, ...]
    source_mentions: tuple[dict[str, Any], ...]
    secondary_timestamp_seconds: float | None = None
    secondary_reason: str | None = None


FrameExtractor = Callable[[float, Path], None]
VisionAnalyzer = Callable[[Path], tuple[dict[str, Any], dict[str, Any]]]


def _ffmpeg() -> list[str]:
    command = ffmpeg_command()
    value = command[0]
    if shutil.which(value) or Path(value).is_file():
        return command
    raise PipelineError("ffmpeg is not installed or discoverable; set FFMPEG_COMMAND or add ffmpeg to PATH")


def _safe_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("_") or "item"


def _visual_anchors_for_event(event: dict[str, Any], by_id: dict[str, Utterance]) -> list[dict[str, Any]]:
    """Re-validate the two ranked DS visual anchors before extraction.

    The text-event validator has already proved that every quote is literal.
    This stage additionally verifies the persisted occurrence selection before
    using it as a frame timestamp.  Repeated phrases are valid evidence; they
    are only ambiguous until one occurrence has been selected.
    """

    event_rows: list[Utterance] = []
    for row_id in event.get("rows") or []:
        row = by_id.get(str(row_id))
        if row is None:
            raise PipelineError(f"Delivery {event.get('id')} references unknown Row ID {row_id}")
        event_rows.append(row)
    if not event_rows:
        raise PipelineError(f"Delivery {event.get('id')} has no rows")
    event_ids = {row.id for row in event_rows}
    route = set(event.get("route") or [])
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    raw_anchors = event.get("visual_anchors") or []
    if len(raw_anchors) > 2:
        raise PipelineError(f"Delivery {event.get('id')} has more than two visual anchors")
    for ordinal, raw in enumerate(raw_anchors, start=1):
        if not isinstance(raw, dict):
            raise PipelineError(f"Delivery {event.get('id')} contains a non-object visual anchor")
        row_id = str(raw.get("row_id") or "")
        quote = str(raw.get("quote_es") or "").strip()
        related = tuple(dict.fromkeys(str(item) for item in (raw.get("related_elements") or [])))
        row = by_id.get(row_id)
        if row is None or row_id not in event_ids or not quote:
            raise PipelineError(f"Invalid stored visual anchor in {event.get('id')}: {row_id!r}")
        if not set(related) <= route or any(element not in TEXT_STAGE_RANK for element in related):
            raise PipelineError(f"Visual anchor references unsupported route elements in {event.get('id')}: {related!r}")
        words = re.findall(r"\w+(?:[-'’]\w+)*", quote, flags=re.UNICODE)
        # Visual anchors may preserve a longer navigation instruction than the
        # strict route evidence because their purpose is timestamp selection.
        if not 1 <= len(words) <= 32:
            raise PipelineError(f"Stored route quote has invalid length in {event.get('id')}: {quote!r}")
        starts = exact_substring_starts(row.text, quote)
        if not starts:
            raise PipelineError(f"Stored route quote is not an exact source span: {quote!r}")
        count = len(starts)
        stored_index = raw.get("quote_occurrence_index")
        stored_start = raw.get("quote_char_start")
        if stored_index is not None:
            if not isinstance(stored_index, int) or isinstance(stored_index, bool) or not 1 <= stored_index <= count:
                raise PipelineError(
                    f"Stored route quote occurrence index is invalid in {event.get('id')}: {quote!r}"
                )
            start = starts[stored_index - 1]
            occurrence_index = stored_index
            resolution = "unique_model_index" if count == 1 else "model_occurrence_index"
        elif stored_start is not None:
            if not isinstance(stored_start, int) or isinstance(stored_start, bool) or stored_start not in starts:
                raise PipelineError(
                    f"Stored route quote position is invalid in {event.get('id')}: {quote!r}"
                )
            start = stored_start
            occurrence_index = starts.index(start) + 1
            resolution = "legacy_persisted_unique" if count == 1 else "legacy_persisted_first_two"
        else:
            start = starts[0]
            occurrence_index = 1
            resolution = "legacy_unique" if count == 1 else "legacy_first_two_occurrences"
        stored_end = raw.get("quote_char_end")
        if stored_end is not None and (
            not isinstance(stored_end, int)
            or isinstance(stored_end, bool)
            or stored_end != start + len(quote)
        ):
            raise PipelineError(
                f"Stored route quote end position is invalid in {event.get('id')}: {quote!r}"
            )
        fallback_start: int | None = None
        fallback_index: int | None = None
        wants_fallback = str(raw.get("anchor_method") or "") == "fallback_first_two_occurrences"
        if wants_fallback:
            if count < 2 or occurrence_index != 1:
                raise PipelineError(
                    f"Stored route quote fallback is invalid in {event.get('id')}: {quote!r}"
                )
            fallback_start = starts[1]
            fallback_index = 2
            if raw.get("fallback_quote_char_start") not in {None, fallback_start}:
                raise PipelineError(
                    f"Stored route quote fallback position is invalid in {event.get('id')}: {quote!r}"
                )
            if raw.get("fallback_quote_occurrence_index") not in {None, fallback_index}:
                raise PipelineError(
                    f"Stored route quote fallback index is invalid in {event.get('id')}: {quote!r}"
                )
            resolution = "fallback_first_two_occurrences"
        elif stored_index is None and count >= 2:
            # Pre-occurrence-index artifacts selected the first matching span.
            # Preserve their evidence and use only the existing follow-up frame
            # slot for the second occurrence instead of adding another task.
            fallback_start = starts[1] if occurrence_index == 1 else starts[0]
            fallback_index = starts.index(fallback_start) + 1
        key = (row_id, quote)
        if key in seen:
            raise PipelineError(f"Duplicate visual anchor in {event.get('id')}: {row_id} {quote!r}")
        ratio = start / max(len(row.text), 1)
        fallback_ratio = (
            fallback_start / max(len(row.text), 1)
            if fallback_start is not None else None
        )
        result.append({
            "selection_rank": int(raw.get("selection_rank") or ordinal),
            "row_id": row_id,
            "quote_es": quote,
            "related_elements": list(related),
            "quote_char_start": start,
            "quote_char_end": start + len(quote),
            "anchor_ratio": round(ratio, 6),
            "anchor_seconds": round(row.start + ratio * max(row.end - row.start, 0.0), 3),
            "anchor_method": resolution,
            "quote_occurrence_index": occurrence_index,
            "quote_occurrence_count": count,
            "fallback_quote_char_start": fallback_start,
            "fallback_quote_occurrence_index": fallback_index,
            "fallback_anchor_seconds": (
                round(row.start + fallback_ratio * max(row.end - row.start, 0.0), 3)
                if fallback_ratio is not None else None
            ),
        })
        seen.add(key)
    result.sort(key=lambda item: (item["selection_rank"], item["row_id"], item["quote_char_start"]))
    return result


def plan_visual_cta_tasks(transcript: Transcript, events: dict[str, Any]) -> list[VisualCTATask]:
    """Build stable, deduplicated visual tasks from validated DS route quotes."""

    if events.get("transcript_id") != transcript.transcript_id:
        raise PipelineError("CTA events do not belong to this transcript")
    by_id = {row.id: row for row in transcript.utterances}
    tasks: list[VisualCTATask] = []
    for event in events.get("deliveries") or []:
        delivery_id = str(event.get("id") or "")
        if not delivery_id:
            raise PipelineError("Delivery event has no ID")
        anchors = _visual_anchors_for_event(event, by_id)
        for ordinal, anchor_item in enumerate(anchors, start=1):
            row_id = anchor_item["row_id"]
            anchor = float(anchor_item["anchor_seconds"])
            elements = tuple(anchor_item["related_elements"])
            task_id = "_".join((_safe_part(delivery_id), _safe_part(row_id), f"{ordinal:02d}"))
            tasks.append(VisualCTATask(
                task_id=task_id,
                delivery_id=delivery_id,
                row_id=row_id,
                anchor_seconds=anchor,
                expected_text_elements=elements,
                source_mentions=(anchor_item,),
                secondary_timestamp_seconds=(
                    float(anchor_item["fallback_anchor_seconds"])
                    if anchor_item.get("fallback_anchor_seconds") is not None else None
                ),
                secondary_reason=(
                    "alternate_exact_occurrence"
                    if anchor_item.get("fallback_anchor_seconds") is not None else None
                ),
            ))
    return tasks


def validate_visual_facts(payload: Any) -> dict[str, Any]:
    keys = {"visible_elements", "trading_platforms"}
    if not isinstance(payload, dict) or set(payload) != keys:
        missing = sorted(keys - set(payload)) if isinstance(payload, dict) else sorted(keys)
        extra = sorted(set(payload) - keys) if isinstance(payload, dict) else []
        raise PipelineError(f"Visual CTA JSON keys mismatch; missing={missing}, extra={extra}")
    elements = payload["visible_elements"]
    if not isinstance(elements, list) or len(elements) != len(set(elements)) or any(item not in VISIBLE_ELEMENTS for item in elements):
        raise PipelineError("Invalid visual CTA visible_elements")
    platforms = payload["trading_platforms"]
    if not isinstance(platforms, list) or len(platforms) != len(set(platforms)) or any(not isinstance(item, str) or not item.strip() for item in platforms):
        raise PipelineError("trading_platforms must be a unique list of non-empty strings")
    return payload


def _expected_rank(task: VisualCTATask) -> tuple[int, int] | None:
    values = [TEXT_STAGE_RANK[element] for element in task.expected_text_elements if TEXT_STAGE_RANK[element] is not None]
    return (min(values), max(values)) if values else None


def choose_single_retry(task: VisualCTATask, facts: dict[str, Any], *, duration: float) -> float | None:
    """Return the sole follow-up timestamp, or ``None`` when none is justified.

    The VLM never sees this expected text stage.  The comparison happens only
    here, after factual recognition, to decide the direction of a bounded
    search.  A factually useful but mismatched initial image is still retained.
    """

    expected = _expected_rank(task)
    visible_ranks = sorted(VISUAL_STAGE_RANK[item] for item in facts["visible_elements"] if item in VISUAL_STAGE_RANK)
    if expected is None:
        return None
    if visible_ranks and not (visible_ranks[-1] < expected[0] or visible_ranks[0] > expected[1]):
        return None
    offset = SHIFT_SECONDS
    if visible_ranks and visible_ranks[0] > expected[1]:
        offset = -SHIFT_SECONDS
    candidate = min(max(task.anchor_seconds + offset, 0.0), max(duration, 0.0))
    return None if abs(candidate - task.anchor_seconds) < 0.001 else round(candidate, 3)


def _encode_jpeg(source: Image.Image, destination: Path) -> None:
    image = source.convert("RGB")
    image.thumbnail((MAX_FRAME_WIDTH, MAX_FRAME_HEIGHT), Image.Resampling.LANCZOS)
    for quality in (88, 82, 76, 70, 64, 58, 52):
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True)
        if buffer.tell() <= MAX_FRAME_BYTES:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(buffer.getvalue())
            return
    raise PipelineError(f"Could not compress VLM frame below {MAX_FRAME_BYTES} bytes")


def extract_cta_frame(video: Path, timestamp: float, destination: Path) -> None:
    """Extract one neutral JPEG for VLM; no crop, OCR, or image enhancement."""

    if destination.exists():
        try:
            with Image.open(destination) as image:
                if image.width <= MAX_FRAME_WIDTH and image.height <= MAX_FRAME_HEIGHT and destination.stat().st_size <= MAX_FRAME_BYTES:
                    return
        except OSError:
            pass
    destination.parent.mkdir(parents=True, exist_ok=True)
    raw = destination.with_suffix(".raw.jpg")
    command = [
        *_ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{timestamp:.3f}",
        "-i", str(video), "-frames:v", "1", "-q:v", "2", "-y", str(raw),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if completed.returncode or not raw.exists():
        raise PipelineError(f"ffmpeg failed at {timestamp:.3f}: {completed.stderr[-500:]}")
    try:
        with Image.open(raw) as image:
            _encode_jpeg(image, destination)
    finally:
        raw.unlink(missing_ok=True)


def _parse_visual_response(value: str) -> dict[str, Any]:
    text = strip_fences(value)
    match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        raise PipelineError("VLM response contains no JSON object")
    return validate_visual_facts(json.loads(match.group(0)))


def _image_data_url(path: Path) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _curl_json(url: str, key: str, payload: dict[str, Any], *, user_agent: str | None = None) -> tuple[dict[str, Any], dict[str, str], float]:
    payload_path: Path | None = None
    header_path: Path | None = None
    started = time.monotonic()
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", encoding="utf-8", delete=False) as stream:
            json.dump(payload, stream, ensure_ascii=False)
            payload_path = Path(stream.name)
        with tempfile.NamedTemporaryFile(suffix=".headers", delete=False) as stream:
            header_path = Path(stream.name)
        config = [
            f'url = "{url}"', 'request = "POST"', f'header = "Authorization: Bearer {key}"',
            'header = "Content-Type: application/json"',
            f'data-binary = "@{str(payload_path).replace(chr(92), "/")}"',
            f'dump-header = "{str(header_path).replace(chr(92), "/")}"',
            "silent", "show-error", "fail-with-body", "max-time = 240",
        ]
        if user_agent:
            config.insert(3, f'header = "User-Agent: {user_agent}"')
        completed = subprocess.run([*curl_command(), "--config", "-"], input="\n".join(config), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=255)
        headers: dict[str, str] = {}
        if header_path.exists():
            for line in header_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if ":" in line:
                    key_name, value = line.split(":", 1)
                    headers[key_name.strip().lower()] = value.strip()
        if completed.returncode:
            retry_after = headers.get("retry-after")
            retry_hint = f" retry-after={retry_after}" if retry_after else ""
            raise PipelineError(f"VLM curl exit {completed.returncode}:{retry_hint} {(completed.stderr or completed.stdout)[-500:]}")
        return json.loads(completed.stdout), headers, time.monotonic() - started
    finally:
        if payload_path:
            payload_path.unlink(missing_ok=True)
        if header_path:
            header_path.unlink(missing_ok=True)


def make_vision_analyzer(provider: str, model: str, reasoning_effort: str = "low") -> VisionAnalyzer:
    """Create a blind VLM adapter.  No expected CTA stage is sent to it."""

    if provider not in {"agy", "hydra", "groq"}:
        raise PipelineError("VLM provider must be agy, hydra, or groq")

    def analyze_once(image: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        if provider == "agy":
            command = [
                "--model", model, "--effort", reasoning_effort,
                "--dangerously-skip-permissions", "--disable-slash-commands",
                "--output-format", "json", "--print-timeout", "240s", "-p",
                f"Analyze @{image.resolve()}.\n\n{VISUAL_CTA_PROMPT}\nDo not modify files or run commands.",
            ]
            started = time.monotonic()
            invocation = run_agy(command, timeout=260, image=image)
            completed = invocation.completed
            if completed.returncode:
                raise PipelineError(f"AGY VLM exit {completed.returncode}: {(completed.stderr or completed.stdout)[-500:]}")
            try:
                facts, usage = parse_agy_output(completed.stdout)
            except (PipelineError, ValueError, TypeError, KeyError) as exc:
                # Preserve a bounded diagnostic for retry logs.  CLI output has
                # no secrets and is needed to distinguish a model result from a
                # temporary AGY transport/status failure.
                raise PipelineError(f"{exc}: {completed.stdout[-500:]}") from exc
            return validate_visual_facts(facts), {
                "provider": "agy", "model": model, "reasoning_effort": reasoning_effort,
                "account_id": invocation.account_id, "failover_from": invocation.failover_from,
                "transport": invocation.transport,
                "effective_model": invocation.effective_model or model,
                "elapsed_seconds": round(time.monotonic() - started, 3), "usage": usage,
            }

        content = [{"type": "text", "text": VISUAL_CTA_PROMPT}, {"type": "image_url", "image_url": {"url": _image_data_url(image)}}]
        payload: dict[str, Any] = {
            "model": model, "temperature": 0, "max_tokens": 500,
            "messages": [{"role": "user", "content": content}],
        }
        if provider == "hydra":
            payload["reasoning_effort"] = reasoning_effort
            url, key, agent = "https://api.hydraai.ru/v1/chat/completions", get_secret("HYDRA_API_KEY"), None
        else:
            payload.update({"reasoning_effort": "none", "reasoning_format": "hidden", "top_p": 0.8})
            url, key, agent = "https://api.groq.com/openai/v1/chat/completions", get_secret("GROQ_API_KEY"), "stream-quality-visual-cta/1.0"
        raw, headers, elapsed = _curl_json(url, key, payload, user_agent=agent)
        if raw.get("error"):
            raise PipelineError(f"{provider} VLM API error: {str(raw['error'])[:500]}")
        try:
            facts = _parse_visual_response(str(raw["choices"][0]["message"]["content"]))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise PipelineError(f"{provider} VLM response is invalid: {exc}") from exc
        usage = raw.get("usage") or {}
        metadata: dict[str, Any] = {
            "provider": provider, "model": model, "reasoning_effort": payload.get("reasoning_effort"),
            "elapsed_seconds": round(elapsed, 3), "usage": usage,
            "rate_limits": {name: value for name, value in headers.items() if name == "retry-after" or name.startswith("x-ratelimit")},
        }
        if provider == "hydra":
            metadata["cash_cost_rub"] = usage.get("cost_request")
        return facts, metadata

    def analyze(image: Path) -> tuple[dict[str, Any], dict[str, Any]]:
        """Retry only transport, timeout, or structured-output failures.

        The image and prompt are unchanged on every attempt.  Semantic model
        responses are accepted as-is and never retried or voted over.
        """
        technical_errors: list[str] = []
        for attempt in range(1, VLM_TECHNICAL_ATTEMPTS + 1):
            try:
                facts, metadata = analyze_once(image)
                metadata["technical_attempts"] = attempt
                if technical_errors:
                    metadata["technical_errors"] = technical_errors
                return facts, metadata
            except PipelineError as exc:
                technical_errors.append(str(exc)[-500:])
                if attempt >= VLM_TECHNICAL_ATTEMPTS:
                    raise PipelineError(
                        f"{provider} VLM failed after {attempt} technical attempts: {technical_errors[-1]}"
                    ) from exc
                # Exponential backoff stops simultaneous workers from
                # immediately retrying together.  A provider-supplied
                # Retry-After always acts as the lower bound.
                exponential = min(VLM_TECHNICAL_RETRY_MAX_SECONDS, VLM_TECHNICAL_RETRY_BASE_SECONDS * (2 ** (attempt - 1)))
                hinted = re.search(r"\bretry-after=(\d+(?:\.\d+)?)", str(exc), flags=re.IGNORECASE)
                retry_after = float(hinted.group(1)) if hinted else 0.0
                delay = max(exponential, retry_after) + random.uniform(0.0, VLM_TECHNICAL_JITTER_SECONDS)
                time.sleep(delay)

    return analyze


def _frame_record(task: VisualCTATask, attempt: int, timestamp: float, frame: Path, facts: dict[str, Any], metadata: dict[str, Any]) -> dict[str, Any]:
    with Image.open(frame) as image:
        dimensions = [image.width, image.height]
    return {
        "attempt": attempt,
        "timestamp_seconds": round(timestamp, 3),
        "frame_path": str(frame),
        "frame_sha256": hashlib.sha256(frame.read_bytes()).hexdigest(),
        "frame_dimensions": dimensions,
        "facts": facts,
        "metadata": metadata,
    }


def aggregate_visual_deliveries(tasks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the only consumer-facing VLM result: facts per Delivery event.

    Frame times, quote anchors, individual attempts, and provider metadata are
    deliberately retained in the audit but excluded here.  A later layer may
    interpret this inventory together with text-only CTA facts.
    """

    grouped: dict[str, dict[str, set[str]]] = {}
    for task in tasks:
        delivery_id = str(task["delivery_id"])
        bucket = grouped.setdefault(delivery_id, {"visual_elements": set(), "trading_platforms": set()})
        for attempt in task.get("attempts") or []:
            facts = attempt.get("facts") or {}
            bucket["visual_elements"].update(str(item) for item in facts.get("visible_elements") or [])
            bucket["trading_platforms"].update(str(item) for item in facts.get("trading_platforms") or [])
    return [
        {
            "delivery_id": delivery_id,
            "visual_elements": sorted(values["visual_elements"]),
            "trading_platforms": sorted(values["trading_platforms"], key=str.casefold),
        }
        for delivery_id, values in sorted(grouped.items())
    ]


def validate_visual_sampling(result: dict[str, Any]) -> None:
    """Reject a persisted VLM audit whose frames no longer match its anchors."""

    duration = float(result.get("source_duration_seconds") or 0)
    if duration <= 0:
        raise PipelineError("Visual CTA audit has no valid source duration")
    for task in result.get("tasks") or []:
        anchor = float(task.get("anchor_seconds") or -1)
        attempts = task.get("attempts") or []
        if not 0 <= anchor <= duration or not 1 <= len(attempts) <= 2:
            raise PipelineError(f"Invalid visual sampling task {task.get('task_id')}")
        if abs(float(attempts[0].get("timestamp_seconds") or -1) - anchor) > 0.001:
            raise PipelineError(f"Initial frame is not at its quote anchor for {task.get('task_id')}")
        for item in attempts:
            frame = Path(str(item.get("frame_path") or ""))
            if not frame.is_file() or not item.get("frame_sha256") or not item.get("frame_dimensions"):
                raise PipelineError(f"Missing audited frame for {task.get('task_id')}")
        if len(attempts) == 2:
            shifted = float(attempts[1].get("timestamp_seconds") or -1)
            follow_up_kind = task.get("follow_up_kind")
            if follow_up_kind == "alternate_exact_occurrence":
                expected_follow_up = task.get("follow_up_timestamp_seconds")
                if not isinstance(expected_follow_up, (int, float)) or abs(shifted - float(expected_follow_up)) > 0.001:
                    raise PipelineError(f"Alternate occurrence frame is not at its stored anchor for {task.get('task_id')}")
            elif abs(abs(shifted - anchor) - SHIFT_SECONDS) > 0.001 and shifted not in {0.0, duration}:
                raise PipelineError(f"Shifted frame is not a bounded +/- {SHIFT_SECONDS:g}s retry for {task.get('task_id')}")


def evaluate_visual_cta_samples(
    sampling: dict[str, Any],
    output_dir: Path,
    analyzer: VisionAnalyzer,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Run another VLM over an immutable, already audited frame plan.

    This keeps a model comparison honest: every compared model sees exactly the
    same JPEGs and never steers screenshot selection itself.
    """

    artifact_path = output_dir / "visual_cta_analysis.json"
    if artifact_path.exists() and not force:
        cached = read_json(artifact_path)
        if cached.get("sampling_signature") == sampling.get("sampling_signature") and cached.get("prompt_version") == VISUAL_CTA_PROMPT_VERSION:
            return cached
    validate_visual_sampling(sampling)
    records: list[dict[str, Any]] = []
    for source_task in sampling.get("tasks") or []:
        attempts: list[dict[str, Any]] = []
        for source_attempt in source_task["attempts"]:
            frame = Path(source_attempt["frame_path"])
            facts, metadata = analyzer(frame)
            attempts.append(_frame_record(
                VisualCTATask(
                    str(source_task["task_id"]), str(source_task["delivery_id"]), str(source_task["row_id"]),
                    float(source_task["anchor_seconds"]), tuple(source_task.get("expected_text_elements") or ()), (),
                ),
                int(source_attempt["attempt"]), float(source_attempt["timestamp_seconds"]), frame,
                validate_visual_facts(facts), metadata,
            ))
        records.append({
            "task_id": source_task["task_id"], "delivery_id": source_task["delivery_id"],
            "row_id": source_task["row_id"], "anchor_seconds": source_task["anchor_seconds"],
            "expected_text_elements": source_task.get("expected_text_elements") or [],
            "source_mentions": source_task.get("source_mentions") or [], "attempts": attempts,
            "follow_up_kind": source_task.get("follow_up_kind"),
            "follow_up_timestamp_seconds": source_task.get("follow_up_timestamp_seconds"),
            "sampling_status": source_task.get("sampling_status"),
        })
    result = {
        "transcript_id": sampling["transcript_id"], "prompt_version": VISUAL_CTA_PROMPT_VERSION,
        "source_duration_seconds": sampling["source_duration_seconds"],
        "sampling_signature": sampling["sampling_signature"], "tasks": records,
        "deliveries": aggregate_visual_deliveries(records),
    }
    write_json(artifact_path, result)
    return result


def run_visual_cta_search(
    transcript: Transcript,
    events: dict[str, Any],
    video: Path,
    output_dir: Path,
    analyzer: VisionAnalyzer,
    *,
    force: bool = False,
    frame_extractor: FrameExtractor | None = None,
) -> dict[str, Any]:
    """Extract/analyze at most two frames for each of two DS-selected anchors.

    ``analyzer`` is intentionally injected so all scheduling and validation can
    be tested without a real model.  Its only input is the image path.
    """

    artifact_path = output_dir / "visual_cta_analysis.json"
    events_signature = hashlib.sha256(json.dumps(events.get("deliveries") or [], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    if artifact_path.exists() and not force:
        cached = read_json(artifact_path)
        if cached.get("transcript_id") == transcript.transcript_id and cached.get("events_signature") == events_signature and cached.get("prompt_version") == VISUAL_CTA_PROMPT_VERSION:
            return cached
    if not video.is_file():
        raise PipelineError(f"CTA visual search requires a local video: {video}")
    tasks = plan_visual_cta_tasks(transcript, events)
    # Fireflies stores Transcript.duration in minutes, while utterance start/end
    # values and ffmpeg seek timestamps are seconds.  Derive the VLM seek bound
    # from the latter to avoid clamping a late-stream retry to the first minute.
    duration_seconds = max((row.end for row in transcript.utterances), default=0.0)
    if duration_seconds <= 0:
        raise PipelineError("CTA visual search cannot derive duration from transcript utterances")
    frames_dir = output_dir / "visual_cta" / "frames"
    extractor = frame_extractor or (lambda timestamp, path: extract_cta_frame(video, timestamp, path))
    records: list[dict[str, Any]] = []
    for task in tasks:
        attempts: list[dict[str, Any]] = []
        initial = frames_dir / f"{task.task_id}_initial.jpg"
        # `force` is a request for a genuinely fresh visual run.  Do not reuse
        # an old JPEG that may have been extracted under different seek bounds
        # or sampling logic (for example, before a timestamp-unit correction).
        if force:
            initial.unlink(missing_ok=True)
        extractor(task.anchor_seconds, initial)
        facts, metadata = analyzer(initial)
        facts = validate_visual_facts(facts)
        attempts.append(_frame_record(task, 1, task.anchor_seconds, initial, facts, metadata))
        retry_timestamp = task.secondary_timestamp_seconds
        retry_reason = task.secondary_reason
        if retry_timestamp is None:
            retry_timestamp = choose_single_retry(task, facts, duration=duration_seconds)
            retry_reason = "bounded_shift" if retry_timestamp is not None else None
        if retry_timestamp is not None:
            suffix = "alternate_occurrence" if retry_reason == "alternate_exact_occurrence" else "shifted"
            retry = frames_dir / f"{task.task_id}_{suffix}.jpg"
            if force:
                retry.unlink(missing_ok=True)
            extractor(retry_timestamp, retry)
            retry_facts, retry_metadata = analyzer(retry)
            attempts.append(_frame_record(task, 2, retry_timestamp, retry, validate_visual_facts(retry_facts), retry_metadata))
        records.append({
            "task_id": task.task_id,
            "delivery_id": task.delivery_id,
            "row_id": task.row_id,
            "anchor_seconds": task.anchor_seconds,
            "expected_text_elements": list(task.expected_text_elements),
            "source_mentions": list(task.source_mentions),
            "attempts": attempts,
            "follow_up_kind": retry_reason,
            "follow_up_timestamp_seconds": retry_timestamp,
            "sampling_status": "second_frame_checked" if len(attempts) == 2 else "initial_frame_kept",
        })
    result = {
        "transcript_id": transcript.transcript_id,
        "prompt_version": VISUAL_CTA_PROMPT_VERSION,
        "events_signature": events_signature,
        "source_duration_seconds": round(duration_seconds, 3),
        "max_frame_resolution": [MAX_FRAME_WIDTH, MAX_FRAME_HEIGHT],
        "retry_policy": {
            "max_follow_up_attempts": 1,
            "shift_seconds": SHIFT_SECONDS,
            "alternate_exact_occurrence_uses_follow_up_slot": True,
        },
        "tasks": records,
        "deliveries": aggregate_visual_deliveries(records),
    }
    result["sampling_signature"] = hashlib.sha256(json.dumps([
        {
            "task_id": item["task_id"],
            "attempts": [
                {"timestamp_seconds": attempt["timestamp_seconds"], "frame_sha256": attempt["frame_sha256"]}
                for attempt in item["attempts"]
            ],
        }
        for item in records
    ], ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    validate_visual_sampling(result)
    write_json(artifact_path, result)
    write_json(output_dir / "visual_cta" / "frames_extracted.json", {
        "transcript_id": transcript.transcript_id,
        "frame_count": sum(len(item["attempts"]) for item in records),
        "task_count": len(records),
    })
    return result


def _load_transcript(path: Path) -> Transcript:
    raw = read_json(path)
    rows = [Utterance(
        id=str(item["id"]), index=int(item["index"]), start=float(item["start"]), end=float(item["end"]),
        speaker=str(item.get("speaker") or ""), text=str(item.get("text") or ""), raw_text=str(item.get("raw_text") or ""),
    ) for item in raw.get("utterances") or []]
    return Transcript(str(raw["transcript_id"]), str(raw.get("title") or ""), raw.get("date") or "", float(raw.get("duration") or 0), str(raw.get("url") or ""), rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Targeted blind VLM analysis of CTA route screenshots")
    parser.add_argument("output_dir", type=Path, help="Existing outputs/<transcript_id> directory")
    parser.add_argument("--video", type=Path, required=True, help="Local source MP4 retained before cleanup")
    parser.add_argument("--provider", choices=("agy", "hydra", "groq"), required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--reasoning-effort", default="low")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    output_dir = args.output_dir.resolve()
    transcript = _load_transcript(output_dir / "transcript.json")
    result = run_visual_cta_search(
        transcript, read_json(output_dir / "setups_deliveries.json"), args.video.resolve(), output_dir,
        make_vision_analyzer(args.provider, args.model, args.reasoning_effort), force=args.force,
    )
    print(json.dumps({"transcript_id": transcript.transcript_id, "tasks": len(result["tasks"]), "artifact": str((output_dir / "visual_cta_analysis.json").resolve())}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
