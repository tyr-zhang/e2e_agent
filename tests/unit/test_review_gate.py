from __future__ import annotations

import pytest

from webprobe.review.gate import GateError, ReviewGate
from webprobe.review.state import StateError, can_transition, transition
from webprobe.schemas import Assertion, DefectCandidate, Step, TestSpec


def _spec(sid="CASE-0001", observed=False, frozen=False, status="draft"):
    assertions = [Assertion(kind="not_match", target="n.total", expect_not="-",
                            source="invariant:no_negative_money")]
    if observed or frozen:
        assertion = Assertion(kind="visible_text", target="n.hint", source="observed",
                              observed="优惠券已失效", question="期望吗?")
        if frozen:
            assertion.expect = "优惠券已失效"
            assertion.frozen_known_issue = "DEF-0009"
            assertion.frozen_reason = "排期修复"
        assertions.append(assertion)
    return TestSpec(id=sid, title=f"spec {sid}", steps=[Step(action="浏览")],
                    assertions=assertions, status=status)


def _defect(did="DEF-0001", spec_id=None, node="node_checkout", detail="提示文案错误"):
    return DefectCandidate(id=did, title=f"[review] {detail}", source="review",
                           node_id=node, detail=detail, spec_id=spec_id)


class TestApprovalHardRules:
    def test_unfilled_observed_cannot_be_approved(self):
        gate = ReviewGate(specs=[_spec(observed=True)])
        with pytest.raises(GateError):
            gate.approve("CASE-0001", by="hasty")

    def test_batch_with_unfilled_observed_rejected_entirely(self):
        gate = ReviewGate(specs=[_spec("CASE-0001"), _spec("CASE-0002", observed=True)])
        with pytest.raises(GateError):
            gate.batch_approve(["CASE-0001", "CASE-0002"], by="batch")

    def test_fill_then_approve(self):
        gate = ReviewGate(specs=[_spec(observed=True)])
        gate.fill_expectation("CASE-0001", "CASE-0001-A02", "请输入有效的优惠券码")
        gate.approve("CASE-0001", by="careful", dwell_ms=30000)
        assert gate.spec("CASE-0001").status == "approved"
        assert gate.spec("CASE-0001").review.observed_filled == 1

    def test_empty_expectation_rejected(self):
        gate = ReviewGate(specs=[_spec(observed=True)])
        with pytest.raises(GateError):
            gate.fill_expectation("CASE-0001", "CASE-0001-A02", "   ")

    def test_fill_only_allowed_in_draft_or_needs_review(self):
        gate = ReviewGate(specs=[_spec(observed=True)])
        spec = gate.spec("CASE-0001")
        spec.status = "approved"
        with pytest.raises(GateError):
            gate.fill_expectation("CASE-0001", "CASE-0001-A02", "期望值")
        spec.status = "needs_review"
        gate.fill_expectation("CASE-0001", "CASE-0001-A02", "期望值")
        assert spec.assertions[1].expect == "期望值"

    def test_batch_lane_a_only(self):
        gate = ReviewGate(specs=[_spec("CASE-0001"), _spec("CASE-0002")])
        gate.batch_approve(["CASE-0001", "CASE-0002"], by="batch")
        assert all(gate.spec(s).status == "approved" for s in ("CASE-0001", "CASE-0002"))
        assert gate.review_quality()["batch_approved_pct"] == 1.0


class TestDefectQueue:
    def test_review_locked_until_defects_cleared(self):
        gate = ReviewGate(specs=[_spec()], defects=[_defect()])
        assert not gate.review_open()
        gate.resolve_defect("DEF-0001", "confirm", by="r")
        assert gate.review_open()

    def test_wont_fix_freezes_matching_observed(self):
        spec = _spec(observed=True)
        gate = ReviewGate(specs=[spec])
        defect = gate.raise_defect("CASE-0001", "文案不准确")
        gate.resolve_defect(defect.id, "wont-fix", "不影响流程，排期修复", by="r")
        frozen = [a for a in gate.spec("CASE-0001").assertions if a.is_frozen]
        assert frozen and frozen[0].expect == "优惠券已失效"
        assert frozen[0].frozen_known_issue == defect.id
        # wont-fix 解锁后 spec 回到 draft，且 frozen 计为已填写 → 可批量通过
        assert gate.spec("CASE-0001").status == "draft"
        gate.approve("CASE-0001", by="r")
        assert gate.spec("CASE-0001").status == "approved"

    def test_false_positive_keeps_spec_pending(self):
        spec = _spec(observed=True)
        gate = ReviewGate(specs=[spec])
        defect = gate.raise_defect("CASE-0001", "看起来像 bug")
        gate.resolve_defect(defect.id, "false-positive", "截图误报", by="r")
        # 断言回到未填写状态 — 仍不能 approve
        with pytest.raises(GateError):
            gate.approve("CASE-0001", by="r")

    def test_on_defect_fixed_flips_frozen_spec_to_needs_review(self):
        spec = _spec(observed=True)
        gate = ReviewGate(specs=[spec])
        defect = gate.raise_defect("CASE-0001", "文案")
        gate.resolve_defect(defect.id, "wont-fix", "r", by="r")
        gate.approve("CASE-0001", by="r")
        affected = gate.on_defect_fixed(defect.id)
        assert affected and affected[0].status == "needs_review"


class TestStateTransitions:
    def test_happy_path(self):
        assert can_transition("draft", "approved")
        assert can_transition("approved", "quarantine")
        assert can_transition("quarantine", "active")
        assert can_transition("active", "needs_review")
        assert can_transition("needs_review", "approved")

    def test_reject_directly_from_draft(self):
        assert can_transition("draft", "rejected")

    def test_quarantine_back_to_draft_on_bad_first_run(self):
        assert can_transition("quarantine", "draft")

    def test_illegal_transition(self):
        assert not can_transition("draft", "active")
        with pytest.raises(StateError):
            transition(_spec(), "active")


class TestApprovalInheritance:
    def test_semantic_change_invalidates_approval(self):
        old = _spec()
        old.status = "approved"
        gate = ReviewGate(specs=[old])
        new = _spec()
        new.assertions[0].expect_not = "-"
        changed = _spec()
        changed.assertions[0].expect_not = "负"
        gate.reconcile_regeneration([changed])
        assert gate.spec("CASE-0001").status == "needs_review"

    def test_same_semantics_preserve_approval(self):
        old = _spec()
        old.status = "approved"
        old.review.approved_by = "alice"
        gate = ReviewGate(specs=[old])
        same = _spec()
        notes = gate.reconcile_regeneration([same])
        assert gate.spec("CASE-0001").status == "approved"
        assert gate.spec("CASE-0001").review.approved_by == "alice"
        assert any("保留" in n for n in notes)


class TestReviewQuality:
    def test_quality_metrics(self):
        specs = [_spec("CASE-0001"), _spec("CASE-0002", observed=True),
                 _spec("CASE-0003", frozen=True)]
        gate = ReviewGate(specs=specs)
        quality = gate.review_quality()
        assert quality["specs_total"] == 3
        assert quality["observed_assertion_ratio"] > 0
        assert quality["specs_pending_expectation"] == 1
        assert quality["defects_pending"] == 0


class TestPromoteSource:
    def test_observed_promoted_to_requirement(self):
        spec = _spec(observed=True)
        gate = ReviewGate(specs=[spec])
        gate.fill_expectation("CASE-0001", "CASE-0001-A02", "请输入有效的优惠券码")
        gate.promote_source("CASE-0001", "CASE-0001-A02", "R-150",
                            "无效优惠券应提示输入有效券码", "请输入有效的优惠券码")
        promoted = gate.spec("CASE-0001").assertions[1]
        assert promoted.source == "R-150" and promoted.quote

    def test_promote_only_observed(self):
        spec = _spec()
        gate = ReviewGate(specs=[spec])
        with pytest.raises(GateError):
            gate.promote_source("CASE-0001", "CASE-0001-A01", "R-1", "q", "e")


class TestCoverage:
    def test_coverage_gap_reporting(self):
        specs = [_spec("CASE-0001")]
        specs[0].requirements = ["R-087"]
        gate = ReviewGate(specs=specs)
        coverage = gate.coverage(["R-087", "R-091", "R-101"])
        assert coverage["covered"] == 1
        assert coverage["gaps"] == ["R-091", "R-101"]
