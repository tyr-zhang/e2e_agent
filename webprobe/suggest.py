"""AI expectation suggestions for observed assertions (product design §3 ②→③).

An observed assertion has no requirement behind it, so its expected value is
normally a human judgement. The suggestion step pre-fills *advice*: the value
seen during exploration, with the basis spelled out. It never writes `expect`;
the reviewer accepts it through the gate, which records who accepted it.

The suggestion is a restatement of what the app did, not a verdict on whether
that behaviour is correct. The UI says so.
"""

from __future__ import annotations

from .review.gate import ReviewGate
from .schemas import TestSpec


def suggest_for_spec(spec: TestSpec) -> int:
    """Attach suggestions to every unfilled observed assertion. Returns how many."""
    count = 0
    for assertion in spec.observed_assertions():
        if assertion.expect is not None or not assertion.observed:
            continue
        assertion.suggested_expect = assertion.observed
        assertion.suggestion_basis = f"探索时观察到的实际值：{assertion.observed}"
        count += 1
    return count


def suggest_all(gate: ReviewGate) -> int:
    return sum(suggest_for_spec(spec) for spec in gate.specs
               if spec.status in ("draft", "needs_review"))


def accept_suggestions(gate: ReviewGate, spec_id: str, by: str) -> list[str]:
    """Accept every pending suggestion on a spec through the normal fill path,
    so the same validation and filled_by bookkeeping apply as manual entry."""
    spec = gate.spec(spec_id)
    accepted: list[str] = []
    for assertion in spec.unfilled_observed():
        if assertion.suggested_expect:
            gate.fill_expectation(spec_id, assertion.assertion_id,
                                  assertion.suggested_expect, by)
            accepted.append(assertion.assertion_id)
    return accepted
