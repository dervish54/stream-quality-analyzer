"""Canonical, versioned vocabulary for VIP Benefits across the pipeline.

Keep stable IDs, LLM definitions, report labels, display order and legacy
renames together.  Every production and benchmark consumer imports this
module instead of maintaining an independent set of strings.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .core import PipelineError


VIP_BENEFITS_TAXONOMY_VERSION = "vip-benefits-taxonomy-2026-08-30.1"


@dataclass(frozen=True)
class VipBenefit:
    """One stable benefit identifier and all presentation/prompt metadata."""

    id: str
    report_label_ru: str
    definition_en: str
    legacy_ids: tuple[str, ...] = ()


VIP_BENEFITS: tuple[VipBenefit, ...] = (
    VipBenefit(
        "free_access", "БЕСПЛ.ДОСТ.",
        "The VIP/group access has no separate fee, is free, or is obtained simply by registering/funding the broker balance. The phrase that funding the broker balance is enough qualifies even without the word ‘free’.",
    ),
    VipBenefit(
        "extra_daily_sessions", "2 СЕССИИ",
        "Members get additional streams, trading sessions, lower-delay sessions, Google Meet sessions, or two sessions/streams per day. A generic promise of additional VIP streams qualifies even without the number two.",
    ),
    VipBenefit(
        "education_support", "ОБУЧЕНИЕ",
        "Educational materials, trade reviews, learning with the streamer, explanations, support, or answers to questions offered to VIP/community members.",
    ),
    VipBenefit(
        "signal_ai_tools", "БОТЫ/AI",
        "Signal bots, trade generators, signals, or AI chart-analysis tools offered as a VIP/community benefit.",
        legacy_ids=("bots_ai",),
    ),
    VipBenefit(
        "prize_contests", "КОНКУРСЫ",
        "VIP/community contests or giveaways with prizes.",
        legacy_ids=("giveaways_contests",),
    ),
    VipBenefit(
        "deposit_promocodes", "ПРОМОКОДЫ",
        "Promo codes or bonuses that increase the broker deposit.",
    ),
    VipBenefit(
        "trader_community", "КОМЬЮНИТИ",
        "An active trader community, member communication, shared experience, mutual support, or a concrete group value such as access to the streamer's dated, verifiable, publicly shared trading results/history. Merely having a group does not qualify.",
    ),
)

VIP_BENEFIT_TYPES = frozenset(item.id for item in VIP_BENEFITS)
VIP_BENEFIT_BY_ID = {item.id: item for item in VIP_BENEFITS}
VIP_BENEFIT_LEGACY_IDS = {
    legacy: item.id
    for item in VIP_BENEFITS
    for legacy in item.legacy_ids
}


def _validate_taxonomy() -> None:
    if len(VIP_BENEFIT_BY_ID) != len(VIP_BENEFITS):
        raise RuntimeError("VIP Benefits taxonomy contains duplicate canonical IDs")
    if set(VIP_BENEFIT_LEGACY_IDS) & VIP_BENEFIT_TYPES:
        raise RuntimeError("VIP Benefits legacy ID conflicts with a canonical ID")
    legacy_values = [legacy for item in VIP_BENEFITS for legacy in item.legacy_ids]
    if len(set(legacy_values)) != len(legacy_values):
        raise RuntimeError("VIP Benefits taxonomy contains duplicate legacy IDs")
    if any(not item.id.isidentifier() for item in VIP_BENEFITS):
        raise RuntimeError("VIP Benefits taxonomy contains an invalid canonical ID")
    if any(not item.report_label_ru or not item.definition_en for item in VIP_BENEFITS):
        raise RuntimeError("VIP Benefits taxonomy has incomplete category metadata")


_validate_taxonomy()


def render_vip_benefit_definitions() -> str:
    """Render the only category-definition block used in LLM prompts."""
    return "\n".join(f"- {item.id}: {item.definition_en}" for item in VIP_BENEFITS)


def canonicalize_vip_benefits(values: Iterable[object]) -> list[str]:
    """Map historical aliases, preserve order, and reject every unknown ID."""
    canonical: list[str] = []
    for raw in values:
        value = str(raw)
        value = VIP_BENEFIT_LEGACY_IDS.get(value, value)
        if value not in VIP_BENEFIT_TYPES:
            raise PipelineError(f"Unknown VIP benefit alias: {raw!r}")
        if value not in canonical:
            canonical.append(value)
    return canonical
