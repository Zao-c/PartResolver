"""Classify requested work, independently of model transport and retrieval."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

from partresolver import retrieve, work_order_impact

DETERMINISTIC = "deterministic"
LIGHT = "light_model"
FLAGSHIP = "flagship_model"

_ID = work_order_impact.PART_NUMBER.pattern
_POSITION = r"[A-Za-z]?\d+(?:\.\d+)?"
_LOOKUP_PREFIX = r"(?:(?:请|帮我|请帮我)\s*)?(?:查(?:找|询|一下)?\s*)?"
_EXACT_PART = re.compile(
    rf"{_LOOKUP_PREFIX}(?:料号\s*[:：]?\s*)?{_ID}"
    rf"(?:\s+(?:pos\.?|position|位号)\s*[:：]?\s*{_POSITION})?\s*[？?。]?", re.I)
_EXACT_SLOT = re.compile(
    rf"{_LOOKUP_PREFIX}(?:装配|组件|assembly)\s*[:：]?\s*{_ID}\s*(?:[,，]\s*)?"
    rf"(?:pos\.?|position|位号)\s*[:：]?\s*{_POSITION}\s*[？?。]?", re.I)
_COMPLEX = re.compile(
    r"或|和|与|及|同时|分别|多个|比较|对比|差异|改成|修改|删除|先.*再|跨(?:配置|版次|版本)|不确定|"
    r"\b(?:and|or|versus|compare|then|across)\b|[|;；]", re.I)
_PARTS = re.compile(rf"(?<![\d-]){_ID}(?![\d-])")


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    reason: str


def routing_mode(value=None):
    mode = (value if value is not None else os.getenv("PR_ROUTING_MODE", "tiered")).strip().lower()
    if mode not in {"flagship_only", "tiered"}:
        raise ValueError("PR_ROUTING_MODE must be flagship_only or tiered")
    return mode


def _decide(tier, reason, mode):
    if routing_mode(mode) == "flagship_only":
        return RouteDecision(FLAGSHIP, "ab_flagship_only")
    return RouteDecision(tier, reason)


def explicit_slot(text):
    return bool(_EXACT_SLOT.fullmatch(str(text or "").strip()))


def classify(text, mode=None, *, contextual=False):
    raw = str(text or "").strip()
    if (contextual or len(raw) > 90 or _COMPLEX.search(raw)
            or len(retrieve.positions_from_text(raw)) > 1
            or len(retrieve.versions_from_text(raw)) > 1
            or len(_PARTS.findall(raw)) > 1):
        return _decide(FLAGSHIP, "ambiguity_or_cross_context", mode)
    if _EXACT_PART.fullmatch(raw) or _EXACT_SLOT.fullmatch(raw):
        return _decide(DETERMINISTIC, "explicit_identifier", mode)
    return _decide(LIGHT, "single_intent_lookup", mode)


def business_route(action, mode=None):
    """A parsed command has fixed semantics; compound and unsupported ones escalate."""
    tier, reason = {
        "stock_for_part": (DETERMINISTIC, "exact_stock_query"),
        "low_stock": (LIGHT, "single_intent_stock"),
        "work_order_impact": (DETERMINISTIC, "typed_part_query"),
        "compare_slot": (FLAGSHIP, "cross_edition_comparison"),
        "clarify": (FLAGSHIP, "unsupported_or_compound_request"),
    }[action]
    return _decide(tier, reason, mode)
