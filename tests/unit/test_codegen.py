from __future__ import annotations

import pytest

from webprobe.codegen.guardrails import (
    GuardrailError,
    fixture_guard,
    run_all_guardrails,
    selector_guard,
    syntax_guard,
)
from webprobe.codegen.renderer import CodegenError, TestRenderer
from webprobe.schemas import (
    AppModel,
    Assertion,
    Element,
    NodeModel,
    SelectorCandidate,
    Step,
    TestSpec,
)


def _model():
    def element(eid, testid, role="textbox", name="字段", kind="input"):
        return Element(element_id=eid, role=role, name=name, kind=kind, selectors=[
            SelectorCandidate(strategy="testid", value=testid, unique=True, stability="high"),
            SelectorCandidate(strategy="role_name", value=f"{role}|{name}", unique=True),
        ])
    return AppModel(nodes=[NodeModel(
        node_id="node_checkout", url_template="/checkout",
        sample_url="http://x/checkout", elements=[
            element("coupon_input", "coupon-input", name="优惠券码"),
            element("order_total", "order-total", role="generic", name="¥0.00", kind="custom"),
        ])])


def _spec(expect="¥0.00", status="approved"):
    return TestSpec(id="CASE-0009", title="结算 金额", requirements=["R-087"],
                    priority="P0", risk="green",
                    preconditions=[{"role": "customer"}],
                    steps=[Step(action="导航到结算页", node="node_checkout"),
                           Step(action="输入优惠券码 FULL100", element="node_checkout.coupon_input",
                                value="FULL100")],
                    assertions=[
                        Assertion(kind="visible_text", target="node_checkout.order_total",
                                  expect=expect, source="R-087", quote="总额不得为负"),
                        Assertion(kind="not_match", target="node_checkout.order_total",
                                  expect_not="-", source="invariant:no_negative_money"),
                    ], status=status)


class TestRendererBehavior:
    def test_render_produces_guarded_code(self):
        renderer = TestRenderer(_model())
        code = renderer.render_test(_spec())
        assert 'get_by_test_id("coupon-input")' in code
        assert 'as_customer.goto' in code  # role fixture is the page
        assert '@pytest.mark.spec("CASE-0009")' in code
        assert "invariants.assert_clean()" in code
        run_all_guardrails(code, _spec(), _model(), conftest_code="")

    def test_refuses_unapproved_spec(self):
        renderer = TestRenderer(_model())
        with pytest.raises(CodegenError):
            renderer.render_test(_spec(status="draft"))

    def test_refuses_unfilled_observed(self):
        spec = _spec()
        spec.assertions.append(Assertion(kind="visible_text", target="node_checkout.order_total",
                                          source="observed", observed="x", question="q"))
        with pytest.raises(CodegenError):
            TestRenderer(_model()).render_test(spec)

    def test_refuses_unknown_element_ref(self):
        spec = _spec()
        spec.steps.append(Step(action="点击应用", element="node_checkout.nope_btn"))
        with pytest.raises(CodegenError):
            TestRenderer(_model()).render_test(spec)


class TestGuardrails:
    def test_syntax_guard_rejects_bad_python(self):
        with pytest.raises(GuardrailError):
            syntax_guard("def broken(:\n    pass\n")

    def test_selector_guard_rejects_xpath(self):
        code = 'page.locator("xpath=//button")'
        with pytest.raises(GuardrailError):
            selector_guard(code, _model())

    def test_selector_guard_rejects_nth_child(self):
        code = 'page.locator("ul > li:nth-child(2)")'
        with pytest.raises(GuardrailError):
            selector_guard(code, _model())

    def test_selector_guard_rejects_off_model_selector(self):
        code = 'page.get_by_test_id("not-in-the-model")'
        with pytest.raises(GuardrailError):
            selector_guard(code, _model())

    def test_selector_guard_accepts_model_selectors(self):
        code = 'page.get_by_test_id("coupon-input")'
        selector_guard(code, _model())

    def test_fixture_guard_rejects_unknown_fixture(self):
        code = "def test_x(page, mystery_fixture):\n    assert True\n"
        with pytest.raises(GuardrailError):
            fixture_guard(code)

    def test_fixture_guard_accepts_known(self):
        conftest = """
import pytest

@pytest.fixture
def as_customer(browser):
    yield None
"""
        code = "def test_x(page, invariants, as_customer):\n    assert True\n"
        fixture_guard(code, conftest)

    def test_danger_guard_requires_destructive_marker(self):
        from webprobe.codegen.guardrails import danger_guard

        spec = _spec()
        spec.risk = "red"
        code = TestRenderer(_model()).render_test(_spec())  # green-shaped code
        with pytest.raises(GuardrailError):
            danger_guard(spec, code)
