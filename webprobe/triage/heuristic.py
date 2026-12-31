"""Deterministic triage heuristics (design §7.1).

The LLM triage agent uses the same inputs and produces the same verdict
type; these rules are the zero-cost path AND the bias-carrying core the
agent prompt must mirror:

  - diff_app_model is the highest-value discriminator: selector drift and
    real bugs look identical in a trace, but a changed testid in the model
    diff is selector drift, high confidence
  - expectation_was_wrong gets an explicit prior: when the failing
    assertion is `observed` (especially frozen_known_issue) and the new
    value looks *more normal* than the old expectation, the top hypothesis
    is "the dev fixed the bug we froze" — NOT a regression. Without this,
    the test suite actively blocks correct fixes (§4.3.6 ③).
"""

from __future__ import annotations

import re

from ..patterns.engine import match_text_any
from ..schemas import (
    AppModel,
    Evidence,
    FailureRecord,
    ModelDiff,
    TestSpec,
    TriageVerdict,
)
from .dedup import error_kind, failing_element

EXPECT_VS_ACTUAL = re.compile(r"expected[^]*?['\"](.+?)['\"]\s*.*?(?:but got|实际为|received)[^]*?['\"](.*?)['\"]", re.S)


def _expected_actual(message: str) -> tuple[str | None, str | None]:
    """Parse expected vs actual from pytest/playwright failure messages."""
    expected = actual = None
    match = re.search(r"to have text ['\"](.+?)['\"]", message)
    if match:
        expected = match.group(1)
    else:
        match = re.search(r"expected:\s*['\"]?(.*?)['\"]?\s*$", message, re.M)
        if match:
            expected = match.group(1)
    match = re.search(r"Actual value:\s*(.+)", message)
    if match:
        actual = match.group(1).strip()
    else:
        match = re.search(r"(?:but got|实际为|received):\s*['\"]?(.*?)['\"]?\s*$", message, re.M)
        if match:
            actual = match.group(1).strip()
    return expected, actual


def classify(failure: FailureRecord, spec: TestSpec | None,
             diff: ModelDiff | None = None,
             new_model: AppModel | None = None) -> TriageVerdict:
    verdict = TriageVerdict(failure=failure, category="real_bug", confidence="medium",
                            root_cause="", evidence=[], dedup_key="")
    kind = error_kind(failure.message)

    # 0. flaky: passed at least once in attempts
    if failure.outcome == "flaky" or (
        failure.attempt_outcomes and "passed" in failure.attempt_outcomes
    ):
        verdict.category = "flaky_timing"
        verdict.confidence = "high"
        verdict.root_cause = f"时序不稳定: {failure.attempt_outcomes}"
        verdict.evidence.append(Evidence(kind="trace", detail=f"attempts={failure.attempt_outcomes}"))
        return verdict

    # 1. invariant violations are real bugs by definition (no spec needed)
    if failure.invariant_violations:
        verdict.category = "real_bug"
        verdict.confidence = "high" if any(
            "http_5xx" in v or "unhandled" in v for v in failure.invariant_violations
        ) else "medium"
        verdict.root_cause = "不变量违规: " + "; ".join(failure.invariant_violations[:3])
        verdict.evidence.append(Evidence(kind="console", detail="; ".join(failure.invariant_violations[:5])))
        return verdict

    # 2. env errors
    if kind == "env_error":
        verdict.category = "env_issue"
        verdict.confidence = "high"
        verdict.root_cause = "环境/网络不可达"
        return verdict

    # 3. test-code errors
    if kind == "test_error":
        verdict.category = "test_bug"
        verdict.confidence = "high"
        verdict.root_cause = "生成的测试代码自身错误: " + failure.message[:120]
        return verdict

    # 4. locator failures + AppModel diff = selector drift (the discriminator)
    element = failing_element(failure.message)
    if kind == "locator_timeout" and element and diff is not None:
        for change in diff.selector_changes:
            old_value = change.old_best.split(":", 1)[1] if ":" in change.old_best else change.old_best
            if old_value == element or element in change.element_name:
                verdict.category = "selector_drift"
                verdict.confidence = "high"
                verdict.root_cause = (
                    f"{change.node_id}.{change.element_id} 选择器漂移: "
                    f"{change.old_best} → {change.new_best}"
                )
                verdict.evidence.append(Evidence(kind="app_model_diff", detail=verdict.root_cause))
                verdict.healable = True
                verdict.suggested_fix = f"patch_selector: {change.old_best} → {change.new_best}"
                return verdict
        # element gone from the model entirely
        if new_model is not None and spec is not None:
            refs = {a.target for a in spec.assertions} | {s.element for s in spec.steps}
            for ref in refs:
                if ref and new_model.resolve(ref) is None:
                    verdict.category = "spec_outdated"
                    verdict.confidence = "medium"
                    verdict.root_cause = f"AppModel 中元素 {ref} 已不存在(页面改版)"
                    verdict.evidence.append(Evidence(kind="app_model_diff", detail=verdict.root_cause))
                    verdict.needs_review_spec = True
                    return verdict

    # 5. assertion mismatches: apply the expectation_was_wrong prior
    if kind == "assertion_mismatch" and spec is not None:
        expected, actual = _expected_actual(failure.message)
        assertion = _failed_assertion(spec, expected)
        if assertion is not None and assertion.source == "observed":
            looks_fixed = (
                actual is not None
                and match_text_any(expected or "") is not None
                and match_text_any(actual) is None
            )
            if assertion.is_frozen or looks_fixed:
                verdict.category = "expectation_was_wrong"
                verdict.confidence = "high"
                verdict.root_cause = (
                    f"疑似开发已修复被固化的 bug: 断言 {assertion.assertion_id} "
                    f"(observed{', frozen=' + str(assertion.frozen_known_issue) if assertion.is_frozen else ''}) "
                    f"期望 {expected!r} → 实际 {actual!r}"
                )
                verdict.evidence.append(Evidence(
                    kind="assertion_diff", detail=f"expect={expected!r} actual={actual!r}"))
                verdict.needs_review_spec = True
                verdict.suggested_fix = "确认已修复 → 更新期望值(泳道 B)"
                return verdict
            verdict.category = "expectation_was_wrong"
            verdict.confidence = "low"
            verdict.root_cause = f"observed 断言失败，优先怀疑期望值(§4.3.6 ③): {assertion.assertion_id}"
            verdict.needs_review_spec = True
            return verdict
        verdict.category = "real_bug"
        verdict.confidence = "high"
        verdict.root_cause = f"规格断言失败: {failure.message[:160]}"
        if expected is not None:
            verdict.evidence.append(Evidence(kind="assertion_diff", detail=f"expect={expected!r} actual={actual!r}"))
        return verdict

    # 6. locator timeout without diff info
    if kind == "locator_timeout":
        verdict.category = "real_bug"
        verdict.confidence = "medium"
        verdict.root_cause = f"元素未找到(无 AppModel 漂移证据): {element or failure.message[:100]}"
        if diff is None:
            verdict.evidence.append(Evidence(kind="app_model_diff", detail="无新探索 diff 可比对"))
        return verdict

    verdict.root_cause = failure.message[:200]
    return verdict


def _failed_assertion(spec: TestSpec, expected: str | None):
    if expected is None:
        return None
    return next((a for a in spec.assertions
                 if a.expect == expected or a.observed == expected), None)
