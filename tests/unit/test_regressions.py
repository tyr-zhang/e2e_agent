"""Regression tests for defects found in real product flows (re-explore, CI gate,
custom roles, read-only login, cancelled reruns, pytest crashes)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from webprobe import ci
from webprobe.codegen.guardrails import run_all_guardrails
from webprobe.codegen.renderer import CodegenError, TestRenderer, render_conftest
from webprobe.config import DangerRules, RoleTarget
from webprobe.execute import plugin
from webprobe.execute import runner as runner_mod
from webprobe.execute.process import Completed
from webprobe.project import Project
from webprobe.report.builder import build_report
from webprobe.review.gate import ReviewGate
from webprobe.schemas import (
    AppModel,
    Assertion,
    DefectCandidate,
    Element,
    FailureRecord,
    Finding,
    NodeModel,
    ObservedText,
    Precondition,
    RunResult,
    SelectorCandidate,
    Step,
    TestSpec,
    TriageVerdict,
)
from webprobe.schemas import (
    TestOutcome as WpOutcome,
)
from webprobe.workspace import Workspace


def _sel(value: str) -> list[SelectorCandidate]:
    return [SelectorCandidate(strategy="testid", value=value, unique=True, stability="high")]


def _model(findings: list[Finding] | None = None) -> AppModel:
    return AppModel(nodes=[NodeModel(
        node_id="node_checkout", url_template="/checkout",
        sample_url="http://staging.example.test/checkout", title="结算",
        elements=[
            Element(element_id="order_total", role="generic", name="¥20.00",
                    kind="custom", selectors=_sel("order-total")),
            Element(element_id="coupon_hint", role="generic", name="未应用优惠券",
                    kind="custom", selectors=_sel("coupon-hint")),
            Element(element_id="apply_btn", role="button", name="应用优惠",
                    kind="button", selectors=_sel("apply-btn")),
        ],
        invariant_findings=findings or [],
        observed_texts=[ObservedText(element_id="coupon_hint", text="未应用优惠券")],
    )])


def _spec(sid: str, assertions: list[Assertion], **kwargs) -> TestSpec:
    return TestSpec(id=sid, title=f"case {sid}",
                    steps=[Step(action="导航到该页面", node="node_checkout")],
                    assertions=assertions, **kwargs)


@pytest.fixture
def project(tmp_path: Path) -> Project:
    proj = Project.init(tmp_path / "proj")
    proj.save_model(_model())
    return proj


def test_replan_is_stable_and_keeps_adjudicated_defects(project: Project, monkeypatch):
    """Re-exploration used to crash on str spec IDs, then duplicate every case
    and re-lock the review queue with already-decided findings."""
    monkeypatch.setenv("WEBPROBE_REASONER", "heuristic")
    first, defects1, _ = __import__("asyncio").run(project.run_plan(project.load_config()))
    second, defects2, _ = __import__("asyncio").run(project.run_plan(project.load_config()))
    assert [s.id for s in first] == [s.id for s in second]
    assert len(defects1) == len(defects2)

    gate = project.gate()
    for defect in gate.defects_pending():
        gate.resolve_defect(defect.id, "false_positive", "noise", by="me")
    project.save_gate_state(gate)
    __import__("asyncio").run(project.run_plan(project.load_config()))
    assert project.gate().defects_pending() == []


def test_codegen_removes_stale_test_files(project: Project, monkeypatch):
    monkeypatch.setenv("WEBPROBE_REASONER", "heuristic")
    cfg = project.load_config()
    a = _spec("CASE-0001", [Assertion(kind="element_visible", target="node_checkout.order_total",
                                      source="invariant:x")], status="approved")
    b = _spec("CASE-0002", [Assertion(kind="element_visible", target="node_checkout.order_total",
                                      source="invariant:x")], status="approved")
    project.save_spec(a)
    project.save_spec(b)
    __import__("asyncio").run(project.run_codegen(cfg))
    assert (project.tests_dir / "CASE" / "test_case-0001.py").exists()
    project.spec_path("CASE-0001").unlink()
    __import__("asyncio").run(project.run_codegen(cfg))
    assert not (project.tests_dir / "CASE" / "test_case-0001.py").exists()
    assert (project.tests_dir / "CASE" / "test_case-0002.py").exists()


def test_ci_gate_does_not_turn_green_after_observed_failure(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("WEBPROBE_REASONER", "heuristic")
    ws = Workspace(tmp_path / "ws")
    p = ws.create_project("p")["id"]
    s = ws.create_site(p, "s", "http://staging.example.test")["id"]
    su = ws.create_suite(p, s, "c", "提示文案正确")["id"]
    proj = ws.suite_project(p, s, su)
    cfg = proj.load_config()
    proj.save_model(_model([Finding(type="console_errors", severity="high", detail="boom")]))
    obs = _spec("CASE-0001", [Assertion(kind="visible_text", target="node_checkout.coupon_hint",
                                        source="observed", observed="未应用优惠券", question="?",
                                        expect="未应用优惠券", filled_by="me")], status="approved")
    obs.review.approved_by = "me"
    proj.save_spec(obs)
    __import__("asyncio").run(proj.run_codegen(cfg))
    proj.run_triage(RunResult(run_id="run_1", outcomes=[
        WpOutcome(spec_id="CASE-0001", outcome="failed", attempts=["failed"] * 3,
                    message="Locator expected to have text '未应用优惠券' but got '优惠已失效'"),
    ]))
    # A non-frozen expectation filled by a reviewer must stay approved.
    assert proj.load_specs()[0].status == "approved"

    def fake_execute(self, config, run_id=None, markers="not destructive", paths=None):
        (proj.runs_dir / run_id).mkdir(parents=True, exist_ok=True)
        res = RunResult(run_id=run_id, outcomes=[
            WpOutcome(spec_id="CASE-0001", outcome="failed", message="bad")])
        (proj.runs_dir / run_id / "run_result.json").write_text(res.model_dump_json())
        return res

    monkeypatch.setattr(Project, "run_execute", fake_execute)
    result = ci.run_ci(ws, p, s, su)
    assert result.exit_code == ci.EXIT_FAIL
    assert result.failing == ["CASE-0001"]


def test_semantic_hash_covers_inputs_roles_and_requirements():
    base = _spec("CASE-0001", [Assertion(kind="visible_text", target="node_checkout.order_total",
                                         expect="¥20.00", source="invariant:x")],
                 preconditions=[Precondition(role="customer")], requirements=["R-001"])
    digest = base.compute_semantic_hash()

    changed_value = base.model_copy(deep=True)
    changed_value.steps.append(Step(action="输入数量", element="node_checkout.order_total", value="-5"))
    changed_role = base.model_copy(deep=True)
    changed_role.preconditions[0].role = "admin"
    changed_req = base.model_copy(deep=True)
    changed_req.requirements = ["R-099"]
    for variant in (changed_value, changed_role, changed_req):
        assert variant.compute_semantic_hash() != digest


def test_dynamic_role_fixtures_and_relative_goto():
    conftest = render_conftest({
        "shop_admin": RoleTarget("shop_admin", "ops", "SHOP_PASSWORD", "/"),
        "customer": RoleTarget("customer", "buyer", "SHOP_CUSTOMER_PASSWORD", "/"),
    })
    spec = _spec("CASE-0001", [Assertion(kind="element_visible", target="node_checkout.order_total",
                                         source="invariant:x")],
                 status="approved", preconditions=[Precondition(role="shop_admin")])
    code = TestRenderer(_model(), base_url="http://staging.example.test").render_test(spec)
    run_all_guardrails(code, spec, _model(), conftest)
    assert "as_shop_admin" in code and "def as_shop_admin" in conftest
    assert 'BASE_URL + "/checkout"' in code
    assert "staging.example.test/checkout" not in code


def test_read_only_login_exempt_but_business_writes_blocked(monkeypatch):
    rules = DangerRules.load(None)
    rules.read_only = True
    assert rules.match_request("POST", "https://shop.example.test/login") is None
    assert rules.match_request("POST", "https://shop.example.test/api/cart")[0] == "red"

    monkeypatch.setenv("WEBPROBE_READ_ONLY", "1")
    monkeypatch.setenv("WEBPROBE_READ_ONLY_EXEMPT", json.dumps(rules.read_only_exempt_paths))

    class _Route:
        def __init__(self, method: str, url: str):
            self.request = type("R", (), {"method": method, "url": url})()
            self.aborted = None
            self.continued = False

        def abort(self, reason):
            self.aborted = reason

        def continue_(self):
            self.continued = True

    class _Page:
        def route(self, _pattern, handler):
            self.handler = handler

    from webprobe.config import InvariantConfig
    from webprobe.invariants import InvariantCollector

    page = _Page()
    plugin._guard_read_only(page, InvariantCollector(InvariantConfig()))
    login = _Route("POST", "https://shop.example.test/login")
    page.handler(login)
    assert login.continued and login.aborted is None
    write = _Route("POST", "https://shop.example.test/api/cart")
    page.handler(write)
    assert write.aborted == "blockedbyclient"


def test_on_defect_fixed_allows_new_expectation():
    spec = _spec("CASE-0001", [Assertion(kind="visible_text", target="node_checkout.coupon_hint",
                                         source="observed", observed="优惠券已失效", question="?",
                                         expect="优惠券已失效", filled_by="me",
                                         frozen_known_issue="DEF-0001")], status="approved")
    gate = ReviewGate([spec], [DefectCandidate(id="DEF-0001", title="t", source="review",
                                               status="wont_fix", spec_id="CASE-0001")])
    assert gate.on_defect_fixed("DEF-0001")[0].status == "needs_review"
    gate.fill_expectation("CASE-0001", "CASE-0001-A01", "优惠金额已超过订单总额", "me")
    gate.approve("CASE-0001", "me")
    assert spec.assertions[0].expect == "优惠金额已超过订单总额"
    assert spec.assertions[0].frozen_known_issue is None


def test_review_quality_excludes_needs_review():
    spec = _spec("CASE-0001", [Assertion(kind="element_visible", target="node_checkout.order_total",
                                         source="invariant:x")], status="needs_review")
    spec.review.approved_by = "ui"
    assert ReviewGate([spec], []).review_quality()["specs_approved"] == 0


def test_report_blocks_release_on_p0_failure():
    spec = _spec("CASE-0001", [Assertion(kind="visible_text", target="node_checkout.order_total",
                                         expect="¥1.00", source="invariant:x")],
                 status="approved", priority="P0")
    verdict = TriageVerdict(failure=FailureRecord(spec_id="CASE-0001", message="AssertionError"),
                            category="real_bug", confidence="high", root_cause="金额错误")
    report = build_report(RunResult(run_id="r", outcomes=[
        WpOutcome(spec_id="CASE-0001", outcome="failed")]), [spec], [], _model(), [verdict])
    assert report.verdict["releasable"] is False
    assert report.verdict["blockers"]


def test_codegen_refuses_unsupported_step_action():
    spec = TestSpec(id="CASE-0001", title="t", status="approved", steps=[
        Step(action="导航到该页面", node="node_checkout"),
        Step(action="选择配送方式为顺丰", element="node_checkout.order_total", value="SF"),
    ], assertions=[Assertion(kind="element_visible", target="node_checkout.order_total",
                             source="invariant:x")])
    with pytest.raises(CodegenError):
        TestRenderer(_model()).render_test(spec)


def test_pytest_collection_error_is_reported_as_incomplete(tmp_path: Path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "conftest.py").write_text(render_conftest())
    (tests / "test_case_0001.py").write_text(
        "import no_such_module_xyz\n\ndef test_a(page):\n    assert True\n")
    result = runner_mod.run_suite(tests, tmp_path / "run_1", "http://127.0.0.1:1")
    assert result.interrupted == "error"
    assert "ImportError" in result.error_summary
    assert result.outcomes == []


def test_cancel_during_rerun_marks_run_interrupted(tmp_path: Path, monkeypatch):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").write_text("def test_ok():\n    assert True\n")
    (tests / "test_b.py").write_text("def test_bad():\n    assert False, 'always fails'\n")
    calls = []

    def flaky_subprocess(cmd, **kwargs):
        calls.append(len(calls))
        if len(calls) == 1:
            # first pytest run: one passed, one failed
            (kwargs["run_dir"] / "results.jsonl").write_text("\n".join(
                json.dumps(r) for r in [
                    {"nodeid": "test_a.py::test_ok", "spec_id": "CASE-0001",
                     "when": "call", "outcome": "passed", "message": ""},
                    {"nodeid": "test_b.py::test_bad", "spec_id": "CASE-0002",
                     "when": "call", "outcome": "failed", "message": "assert False"},
                ]) + "\n", encoding="utf-8")
            return Completed(1, "", "")
        # cancel arrives during the first rerun
        (kwargs["run_dir"] / "CANCEL").write_text("cancel requested\n")
        return Completed(-15, "", "", cancelled=True)

    monkeypatch.setattr(runner_mod, "run_cancellable", flaky_subprocess)
    result = runner_mod.run_suite(tests, tmp_path / "run_1", "http://127.0.0.1:1")
    assert result.interrupted == "cancelled"
