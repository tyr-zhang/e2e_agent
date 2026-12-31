"""Suspicious-pattern engine (design §4.3.4) — pure rule matching, zero LLM.

Runs as deterministic post-processing on planner output and on observed text.
Assertions that hit a pattern are stripped from specs and become defect
candidates instead of silently-frozen expectations.
"""

from __future__ import annotations

import re

from ..config import PatternConfig, SuspiciousPattern
from ..schemas import Assertion, DefectCandidate, TestSpec

MONEY_HINTS = ("¥", "$", "￥", "元", "amount", "total", "price", "金额", "总价")

# default rules loaded at import so match_text_any works during exploration;
# post_process / strip_suspicious override with the project's explicit config
_PATTERNS: list[SuspiciousPattern] = PatternConfig.load(None).patterns


def _set_patterns(config: PatternConfig) -> None:
    global _PATTERNS
    _PATTERNS = config.patterns


def matches_text(text: str | None, pattern: SuspiciousPattern) -> bool:
    if not pattern.text_regex or not text:
        return False
    try:
        return re.search(pattern.text_regex, text) is not None
    except re.error:
        return False


def is_moneyish(target: str | None) -> bool:
    if not target:
        return False
    t = target.lower()
    return any(h.lower() in t for h in MONEY_HINTS)


def match_assertion(assertion: Assertion) -> str | None:
    """Return the pattern id if this assertion's observed/expected value
    looks like a defect symptom, else None."""
    for pattern in _PATTERNS:
        value = assertion.observed or assertion.expect
        if pattern.target_kind == "money" and not is_moneyish(assertion.target):
            continue
        if matches_text(value, pattern):
            return pattern.id
    return None


def match_text_any(text: str | None) -> str | None:
    for pattern in _PATTERNS:
        if matches_text(text, pattern):
            return pattern.id
    return None


def strip_suspicious(spec: TestSpec, config: PatternConfig) -> tuple[TestSpec, list[str]]:
    """Strip assertions that hit suspicious patterns. Returns (spec, pattern ids)."""
    _set_patterns(config)
    hits: list[str] = []
    kept: list[Assertion] = []
    for assertion in spec.assertions:
        pattern_id = match_assertion(assertion)
        if pattern_id:
            hits.append(pattern_id)
        else:
            kept.append(assertion)
    return spec.model_copy(update={"assertions": kept}), hits


def _refresh(spec: TestSpec) -> TestSpec:
    spec.semantic_hash = spec.compute_semantic_hash()
    return spec


def post_process(plan_specs: list[TestSpec], config: PatternConfig,
                 defect_seq_start: int = 1) -> tuple[list[TestSpec], list[DefectCandidate]]:
    """Design §4.2 post-processing: pull pattern hits out of specs into the
    defect queue. The remaining specs go to draft for the review gate."""
    _set_patterns(config)
    specs: list[TestSpec] = []
    defects: list[DefectCandidate] = []
    seq = defect_seq_start
    for spec in plan_specs:
        kept: list[Assertion] = []
        for assertion in spec.assertions:
            pattern_id = match_assertion(assertion)
            if pattern_id:
                defects.append(DefectCandidate.from_assertion(assertion, spec, pattern_id, seq))
                seq += 1
            else:
                kept.append(assertion)
        if kept:
            specs.append(_refresh(spec.model_copy(update={"assertions": kept})))
    return specs, defects
