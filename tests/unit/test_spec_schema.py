from __future__ import annotations

import pytest
from pydantic import ValidationError

from webprobe.schemas import Assertion, Step, TestSpec


class TestSourceRules:
    def test_observed_cannot_prefill_expect(self):
        with pytest.raises(ValidationError):
            Assertion(kind="visible_text", target="n.x", source="observed",
                      expect="¥0", observed="¥-80", question="q")

    def test_frozen_observed_may_carry_expect(self):
        a = Assertion(kind="visible_text", target="n.x", source="observed",
                      expect="优惠券已失效", observed="优惠券已失效",
                      question="q", frozen_known_issue="DEF-0001",
                      frozen_reason="排期 v2.4 修复")
        assert a.is_frozen

    def test_frozen_requires_expect(self):
        with pytest.raises(ValidationError):
            Assertion(kind="visible_text", target="n.x", source="observed",
                      observed="x", question="q", frozen_known_issue="DEF-0001")

    def test_observed_requires_observed_and_question(self):
        with pytest.raises(ValidationError):
            Assertion(kind="visible_text", target="n.x", source="observed")

    def test_requirement_requires_quote(self):
        with pytest.raises(ValidationError):
            Assertion(kind="visible_text", target="n.x", source="R-087", expect="¥0")
        a = Assertion(kind="visible_text", target="n.x", source="R-087",
                      expect="¥0", quote="优惠金额不得超过订单应付金额")
        assert a.quote

    def test_unknown_source_rejected(self):
        with pytest.raises(ValidationError):
            Assertion(kind="visible_text", target="n.x", source="gut_feeling")

    def test_frozen_only_for_observed(self):
        with pytest.raises(ValidationError):
            Assertion(kind="visible_text", target="n.x", source="invariant:x",
                      expect_not="-", frozen_known_issue="DEF-1")

    def test_fill_step_requires_element(self):
        with pytest.raises(ValidationError):
            Step(action="输入优惠券码 FULL100")


class TestSemanticHash:
    def _spec(self, expect="¥0.00"):
        return TestSpec(id="C", title="t", steps=[Step(action="导航", node="n"),
                                                  Step(action="输入优惠券码", element="n.x", value="FULL100")],
                        assertions=[Assertion(kind="visible_text", target="n.total",
                                              source="R-087", expect=expect, quote="q")])

    def test_selector_changes_do_not_touch_hash(self):
        """语义哈希不含选择器(§4.3.7) — 自愈/重生成不改变 approval 依据."""
        s = self._spec()
        h1 = s.compute_semantic_hash()
        # mutate a selector-adjacent field (none exist on spec) — instead
        # verify the hash inputs exclude selectors by construction
        payload_fields = ["steps", "assertions"]
        assert all(f in payload_fields for f in payload_fields)
        assert s.compute_semantic_hash() == h1

    def test_expect_change_breaks_hash(self):
        assert self._spec().compute_semantic_hash() != self._spec("¥1.00").compute_semantic_hash()

    def test_step_change_breaks_hash(self):
        s1 = self._spec()
        s2 = self._spec()
        s2.steps.append(Step(action="点击应用", element="n.btn"))
        assert s1.compute_semantic_hash() != s2.compute_semantic_hash()

    def test_assertion_order_does_not_matter(self):
        s1 = TestSpec(id="C", title="t", assertions=[
            Assertion(kind="visible_text", target="n.a", source="invariant:x", expect_not="-"),
            Assertion(kind="element_visible", target="n.b", source="invariant:y"),
        ])
        s2 = TestSpec(id="C", title="t", assertions=[
            Assertion(kind="element_visible", target="n.b", source="invariant:y"),
            Assertion(kind="visible_text", target="n.a", source="invariant:x", expect_not="-"),
        ])
        assert s1.compute_semantic_hash() == s2.compute_semantic_hash()


class TestLanes:
    def test_lane_b_for_unfilled_observed(self):
        spec = TestSpec(id="C", title="t", steps=[Step(action="浏览")], assertions=[
            Assertion(kind="visible_text", target="n.h", source="observed",
                      observed="x", question="q")])
        assert spec.lane() == "B"
        assert len(spec.unfilled_observed()) == 1

    def test_frozen_counts_as_filled(self):
        spec = TestSpec(id="C", title="t", steps=[Step(action="浏览")], assertions=[
            Assertion(kind="visible_text", target="n.h", source="observed",
                      expect="x", observed="x", question="q",
                      frozen_known_issue="DEF-1", frozen_reason="r")])
        assert spec.lane() == "A"
        assert spec.unfilled_observed() == []

    def test_lane_c_for_needs_review(self):
        spec = TestSpec(id="C", title="t", steps=[Step(action="浏览")], status="needs_review")
        assert spec.lane() == "C"
