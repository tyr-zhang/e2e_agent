from __future__ import annotations

from webprobe.schemas import (
    AppModel,
    Assertion,
    FailureRecord,
    ModelDiff,
    SelectorChange,
    Step,
    TestSpec,
)
from webprobe.triage.dedup import error_kind, failing_element, group_failures
from webprobe.triage.heuristic import classify


def _spec(observed=False, frozen=False, source="R-087"):
    assertions = [Assertion(kind="visible_text", target="node_checkout.order_total",
                            expect="¥0.00", source=source, quote="总额规则")]
    if observed or frozen:
        a = Assertion(kind="visible_text", target="node_checkout.coupon_hint",
                      source="observed", observed="优惠券已失效", question="q")
        if frozen:
            a.expect = "优惠券已失效"
            a.frozen_known_issue = "DEF-0001"
        assertions.append(a)
    return TestSpec(id="CASE-0009", title="t", steps=[Step(action="浏览")],
                    assertions=assertions)


def _failure(message="", spec_id="CASE-0009", violations=None, attempts=None, outcome="failed"):
    return FailureRecord(spec_id=spec_id, message=message,
                         invariant_violations=violations or [],
                         attempt_outcomes=attempts or ["failed"] * 3, outcome=outcome)


class TestDedup:
    def test_error_kinds(self):
        assert error_kind("TimeoutError: Timeout 30000ms exceeded") == "locator_timeout"
        assert error_kind("AssertionError: Locator expected to have text 'x'") == "assertion_mismatch"
        assert error_kind("invariant_violation: console_errors: boom") == "invariant_violation"
        assert error_kind("net::ERR_CONNECTION_REFUSED") == "env_error"

    def test_failing_element_extracted(self):
        msg = 'TimeoutError ... waiting for get_by_test_id("coupon-input")'
        assert failing_element(msg) == "coupon-input"

    def test_same_cause_failures_group(self):
        failures = [
            _failure('waiting for get_by_test_id("coupon-input")', spec_id="CASE-0006"),
            _failure('waiting for get_by_test_id("coupon-input")', spec_id="CASE-0007"),
        ]
        groups = group_failures(failures)
        assert len(groups) == 1
        assert len(next(iter(groups.values()))) == 2


class TestClassify:
    def test_invariant_violation_is_real_bug(self):
        verdict = classify(_failure(violations=["http_5xx: HTTP 500"]), None)
        assert verdict.category == "real_bug" and verdict.confidence == "high"

    def test_flaky_attempts(self):
        verdict = classify(_failure(attempts=["failed", "passed", "failed"],
                                    outcome="flaky"), None)
        assert verdict.category == "flaky_timing" and verdict.confidence == "high"

    def test_env_error(self):
        verdict = classify(_failure("net::ERR_CONNECTION_REFUSED"), None)
        assert verdict.category == "env_issue"

    def test_test_bug(self):
        verdict = classify(_failure("fixture 'mystery' not found"), None)
        assert verdict.category == "test_bug"

    def test_locator_timeout_with_drift_is_selector_drift(self):
        diff = ModelDiff(selector_changes=[SelectorChange(
            node_id="node_checkout", element_id="coupon_input",
            old_best="testid:coupon-input", new_best="testid:coupon_code_input")])
        verdict = classify(
            _failure('TimeoutError: waiting for get_by_test_id("coupon-input")'),
            _spec(), diff=diff)
        assert verdict.category == "selector_drift"
        assert verdict.confidence == "high" and verdict.healable

    def test_frozen_expectation_failure_is_expectation_was_wrong(self):
        """§4.3.6 ③ — 开发修掉了被固化的 bug,测试必须翻案而不是报回归."""
        spec = _spec(frozen=True)
        message = ("AssertionError: Locator expected to have text '优惠券已失效'\n"
                   "Actual value: 优惠金额已超过订单总额，已按订单总额抵扣")
        verdict = classify(_failure(message), spec)
        assert verdict.category == "expectation_was_wrong"
        assert verdict.confidence == "high"
        assert verdict.needs_review_spec

    def test_plain_observed_failure_prefers_expectation_was_wrong(self):
        spec = _spec(observed=True)
        message = ("AssertionError: Locator expected to have text '优惠券已失效'\n"
                   "Actual value: 优惠金额已超过订单总额")
        verdict = classify(_failure(message), spec)
        assert verdict.category == "expectation_was_wrong"
        assert verdict.needs_review_spec

    def test_requirement_assertion_failure_is_real_bug(self):
        message = ("AssertionError: Locator expected to have text '¥0.00'\n"
                   "Actual value: ¥-80.00")
        verdict = classify(_failure(message), _spec())
        assert verdict.category == "real_bug" and verdict.confidence == "high"

    def test_element_gone_without_diff_is_spec_outdated(self):
        model = AppModel()  # empty: element no longer resolves
        spec = _spec()
        spec.steps.append(Step(action="点击应用", element="node_checkout.gone_btn"))
        verdict = classify(_failure('TimeoutError: waiting for get_by_test_id("gone-btn")'), spec,
                           diff=ModelDiff(), new_model=model)
        assert verdict.category == "spec_outdated"
