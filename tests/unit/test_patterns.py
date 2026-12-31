from __future__ import annotations

from webprobe.config import PatternConfig
from webprobe.patterns.engine import match_assertion, match_text_any, post_process
from webprobe.schemas import Assertion, Step, TestSpec


def _observed(value, target="node_checkout.order_total"):
    return Assertion(kind="visible_text", target=target, source="observed",
                     observed=value, question="这是期望行为吗?")


class TestPatternMatching:
    def test_negative_money(self):
        assert match_text_any("¥-80.00") == "negative_money"
        assert match_text_any("-80.00") == "negative_money"

    def test_money_gate_requires_moneyish_target(self):
        assert match_assertion(_observed("¥-80.00", target="node_checkout.order_total")) == "negative_money"
        assert match_assertion(_observed("¥-80.00", target="node_home.welcome")) is None

    def test_raw_placeholder(self):
        for text in ("undefined", "NaN", "[object Object]", "Infinity"):
            assert match_text_any(text) == "raw_placeholder", text

    def test_tech_error_message(self):
        assert match_text_any("ECONNREFUSED while connecting") == "tech_error_message"

    def test_normal_text_passes(self):
        assert match_text_any("优惠金额已超过订单总额") is None
        assert match_text_any("¥0.00") is None


class TestPostProcess:
    def test_suspicious_observation_stripped_into_defect(self):
        spec = TestSpec(id="CASE-1", title="t", steps=[Step(action="浏览页面")],
                        assertions=[_observed("¥-80.00")])
        specs, defects = post_process([spec], PatternConfig.load(None))
        assert len(defects) == 1
        assert defects[0].pattern_id == "negative_money"
        assert defects[0].spec_id == "CASE-1"
        assert specs == []  # the spec dissolved: nothing left to assert

    def test_clean_observation_stays(self):
        spec = TestSpec(id="CASE-2", title="t", steps=[Step(action="浏览页面")],
                        assertions=[_observed("¥0.00")])
        specs, defects = post_process([spec], PatternConfig.load(None))
        assert len(specs) == 1 and not defects
        assert specs[0].semantic_hash  # hash computed

    def test_mixed_assertions(self):
        spec = TestSpec(id="CASE-3", title="t", steps=[Step(action="浏览页面")], assertions=[
            _observed("¥-80.00"),
            Assertion(kind="not_match", target="node_checkout.order_total",
                      expect_not="-", source="invariant:no_negative_money"),
        ])
        specs, defects = post_process([spec], PatternConfig.load(None))
        assert len(specs) == 1 and len(defects) == 1
        assert len(specs[0].assertions) == 1
