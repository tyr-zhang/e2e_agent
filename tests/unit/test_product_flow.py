"""Product-design guarantees for the new flow:
  - AI suggestions are advice: they never write `expect`; accepting one goes
    through the same gate path (filled_by recorded)
  - the planner-side rule still holds: observed expect cannot be pre-filled
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from webprobe.schemas import TestSpec
from webprobe.suggest import accept_suggestions, suggest_for_spec


def _observed(spec_id: str, observed: str = "/home") -> TestSpec:
    return TestSpec(
        id=spec_id, title=spec_id, requirements=[], steps=[],
        assertions=[{"kind": "url_is", "target": "url", "source": "observed",
                     "observed": observed, "question": "跳转到哪里？"}],
    )


# ------------------------------------------------------------------ suggestions

def test_suggestion_is_advice_and_never_writes_expect():
    spec = _observed("CASE-1")
    assert suggest_for_spec(spec) == 1
    a = spec.assertions[0]
    assert a.suggested_expect == "/home"
    assert a.expect is None
    assert a.filled_by is None
    assert "探索时观察到的实际值" in a.suggestion_basis


def test_accepting_suggestion_goes_through_gate_and_records_who():
    from webprobe.review.gate import ReviewGate

    spec = _observed("CASE-2")
    suggest_for_spec(spec)
    gate = ReviewGate(specs=[spec])
    accepted = accept_suggestions(gate, "CASE-2", by="alice")
    assert len(accepted) == 1
    a = gate.spec("CASE-2").assertions[0]
    assert a.expect == "/home"
    assert a.filled_by == "alice"


def test_accept_with_no_suggestion_returns_empty():
    from webprobe.review.gate import ReviewGate

    spec = _observed("CASE-3")
    gate = ReviewGate(specs=[spec])
    assert accept_suggestions(gate, "CASE-3", by="alice") == []


def test_planner_still_cannot_prefill_observed_expect():
    with pytest.raises(ValidationError, match="不得预填"):
        TestSpec(id="CASE-4", title="x", requirements=[], steps=[],
                 assertions=[{"kind": "url_is", "target": "url", "source": "observed",
                              "observed": "/home", "question": "q", "expect": "/home"}])
