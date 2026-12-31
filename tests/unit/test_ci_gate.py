"""CI gate: decides pass / fail / undecided, and never passes by accident."""

from __future__ import annotations

from xml.etree import ElementTree as ET

from webprobe.ci import (
    EXIT_FAIL,
    EXIT_PASS,
    EXIT_UNDECIDED,
    CiResult,
    evaluate,
    junit_xml,
    markdown,
    run_ci,
)
from webprobe.schemas import RunResult
from webprobe.schemas import TestOutcome as Outcome
from webprobe.workspace import Workspace


def _result(**outcomes: str) -> RunResult:
    return RunResult(run_id="run_1", duration_s=1.5, outcomes=[
        Outcome(spec_id=k.upper().replace("_", "-"), outcome=v, message=f"{k} msg")
        for k, v in outcomes.items()])


def test_evaluate_counts_only_approved_failures():
    result = _result(ok_1="passed", bad_1="failed", known_1="failed", draft_1="failed")
    approved = {"OK-1", "BAD-1", "KNOWN-1"}
    failing, known = evaluate(result, approved, known={"KNOWN-1"}, allow_flaky=False)
    assert failing == ["BAD-1"]          # DRAFT-1 is not approved, so it cannot fail the gate
    assert known == ["KNOWN-1"]          # frozen known issue is reported, not gating


def test_flaky_fails_unless_allowed():
    result = _result(f_1="flaky")
    assert evaluate(result, {"F-1"}, set(), allow_flaky=False)[0] == ["F-1"]
    assert evaluate(result, {"F-1"}, set(), allow_flaky=True)[0] == []


def test_junit_marks_failures_and_known_issues():
    result = _result(ok_1="passed", bad_1="failed", known_1="failed")
    ci = CiResult(EXIT_FAIL, result=result, failing=["BAD-1"], known_issues=["KNOWN-1"])
    root = ET.fromstring(junit_xml(ci, "购物"))
    assert root.find("testsuite").get("failures") == "1"
    cases = {c.get("name"): c for c in root.iter("testcase")}
    assert cases["BAD-1"].find("failure") is not None
    assert cases["KNOWN-1"].find("skipped") is not None
    assert cases["OK-1"].find("failure") is None and cases["OK-1"].find("skipped") is None


def test_markdown_states_the_verdict():
    ci = CiResult(EXIT_PASS, result=_result(ok_1="passed"), message="门禁通过")
    assert markdown(ci, "购物").startswith("## ✅")
    ci = CiResult(EXIT_FAIL, result=_result(bad_1="failed"), failing=["BAD-1"],
                  message="门禁失败：1 条用例未通过")
    assert "❌" in markdown(ci, "购物") and "`BAD-1`" in markdown(ci, "购物")


def test_gate_is_undecided_without_approved_cases(tmp_path):
    ws = Workspace(tmp_path / "ws")
    p = ws.create_project("p")["id"]
    s = ws.create_site(p, "s", "http://127.0.0.1:9000")["id"]   # loopback: verified
    su = ws.create_suite(p, s, "c", "测试")["id"]
    result = run_ci(ws, p, s, su)
    assert result.exit_code == EXIT_UNDECIDED
    assert "没有已通过的用例" in result.message


def test_gate_is_undecided_for_unknown_environment(tmp_path):
    ws = Workspace(tmp_path / "ws")
    p = ws.create_project("p")["id"]
    s = ws.create_site(p, "s", "https://shop.example.com")["id"]
    su = ws.create_suite(p, s, "c", "测试")["id"]
    result = run_ci(ws, p, s, su, environment="nope")
    assert result.exit_code == EXIT_UNDECIDED
    assert "nope" in result.message


def test_coverage_gap_lists_expected_cases_without_any_outcome():
    from webprobe.ci import coverage_gap

    result = _result(ran_1="passed")
    assert coverage_gap(result, {"RAN-1"}) == []
    assert coverage_gap(result, {"RAN-1", "CRASHED-1", "NEVER-1"}) == ["CRASHED-1", "NEVER-1"]


def test_empty_run_is_never_a_pass():
    """Regression: a crashed/empty pytest run produced zero failures and exited 0."""
    from webprobe.ci import coverage_gap

    empty = RunResult(run_id="run_x", outcomes=[])
    assert coverage_gap(empty, {"CASE-1"}) == ["CASE-1"]
    # and therefore the gate must be undecided, not pass: checked end-to-end below


def test_run_ci_is_undecided_when_suite_produces_no_results(tmp_path, monkeypatch):
    """End-to-end on the gate: approved cases exist, the test run returns nothing,
    so the verdict must be EXIT_UNDECIDED (2), never EXIT_PASS (0)."""
    from webprobe.schemas import TestSpec

    ws = Workspace(tmp_path / "ws")
    p = ws.create_project("p")["id"]
    s = ws.create_site(p, "s", "http://127.0.0.1:9000")["id"]
    su = ws.create_suite(p, s, "c", "测试")["id"]
    proj = ws.suite_project(p, s, su)
    spec = TestSpec(id="CASE-1", title="t", requirements=[], steps=[],
                    assertions=[{"kind": "url_is", "target": "url",
                                 "source": "R-001", "expect": "/",
                                 "quote": "首页应可访问"}])
    spec.status = "approved"
    proj.save_spec(spec)

    async def no_codegen(self, config, spec_ids=None):  # noqa: ARG001
        return []

    def empty_execute(self, config, run_id=None, markers="not destructive", paths=None):  # noqa: ARG001
        # the real runner always creates the run directory; mirror that
        (proj.runs_dir / run_id).mkdir(parents=True, exist_ok=True)
        return RunResult(run_id=run_id, outcomes=[])

    monkeypatch.setattr(type(proj), "run_codegen", no_codegen)
    monkeypatch.setattr(type(proj), "run_execute", empty_execute)
    result = run_ci(ws, p, s, su)
    assert result.exit_code == EXIT_UNDECIDED
    assert "无法判定" in result.message and "CASE-1" in result.message
