"""Local dominant-language detection for normalized stream transcripts."""
from __future__ import annotations

from typing import Any

from langdetect import DetectorFactory, LangDetectException, detect_langs


MAX_SAMPLE_CHARACTERS = 12_000
MIN_SAMPLE_CHARACTERS = 120
MIN_CONFIDENCE = 0.70


DetectorFactory.seed = 0


def _sample(transcript: dict[str, Any]) -> str:
    parts: list[str] = []
    length = 0
    for row in transcript.get("utterances") or []:
        text = str(row.get("raw_text") or row.get("text") or "").strip() if isinstance(row, dict) else ""
        if not text:
            continue
        remaining = MAX_SAMPLE_CHARACTERS - length
        if remaining <= 0:
            break
        part = text[:remaining]
        parts.append(part)
        length += len(part) + (1 if len(parts) > 1 else 0)
    return "\n".join(parts)[:MAX_SAMPLE_CHARACTERS]


def detect_transcript_language(transcript: dict[str, Any]) -> dict[str, Any]:
    sample = _sample(transcript)
    result: dict[str, Any] = {
        "language": None,
        "confidence": 0.0,
        "source": "insufficient_text",
        "sample_characters": len(sample),
    }
    if len(sample) < MIN_SAMPLE_CHARACTERS:
        return result
    try:
        values = detect_langs(sample)
    except LangDetectException:
        result["source"] = "language_detector"
        return result
    best = values[0]
    confidence = float(best.prob)
    code = str(best.lang).lower()
    result.update({
        "language": code if confidence >= MIN_CONFIDENCE else None,
        "confidence": confidence,
        "source": "language_detector",
    })
    return result
