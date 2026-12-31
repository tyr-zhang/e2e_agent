"""Unattended gate: `webprobe ci` (product design §4 CI 门禁).

    exit 0  every approved case passed (known issues excluded)
    exit 1  at least one approved case failed or flaked
    exit 2  the gate could not decide: unknown environment, no approved
            cases, or another job is running. Never 0 in these cases, so an
            empty suite cannot pass a pipeline by accident.

Known issues (observed assertions frozen by a won't-fix decision) are reported
but do not fail the gate: they are already accepted in the review.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from xml.etree import ElementTree as ET

from .compare import compare
from .jobs import _select_environment
from .schemas import RunResult
from .workspace import NotFound, Workspace

EXIT_PASS, EXIT_FAIL, EXIT_UNDECIDED = 0, 1, 2


@dataclass
class CiResult:
    exit_code: int
    run_id: str = ""
    result: RunResult | None = None
    failing: list[str] = field(default_factory=list)
    known_issues: list[str] = field(default_factory=list)
    message: str = ""
    comparison: dict | None = None


def evaluate(result: RunResult, approved: set[str], known: set[str],
             allow_flaky: bool) -> tuple[list[str], list[str]]:
    """Return (failing, known_failing) among the approved cases only."""
    failing, known_failing = [], []
    for o in result.outcomes:
        if o.spec_id not in approved:
            continue
        bad = o.outcome == "failed" or (o.outcome == "flaky" and not allow_flaky)
        if not bad:
            continue
        (known_failing if o.spec_id in known else failing).append(o.spec_id)
    return sorted(failing), sorted(known_failing)


def run_ci(ws: Workspace, pid: str, sid: str, suid: str, environment: str | None = None,
           allow_flaky: bool = False) -> CiResult:
    try:
        _select_environment(ws, pid, sid, suid, environment)
    except NotFound as exc:
        return CiResult(EXIT_UNDECIDED, message=str(exc))

    proj = ws.suite_project(pid, sid, suid)
    config = proj.load_config()
    specs = proj.load_specs()
    approved_specs = [s for s in specs if s.status in ("approved", "active")]
    if not approved_specs:
        return CiResult(EXIT_UNDECIDED, message="没有已通过的用例：CI 无法判定，请先在界面中通过用例")
    approved = {s.id for s in approved_specs}
    known = {s.id for s in approved_specs if s.has_frozen_assertions()}

    run_id = f"run_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
    try:
        asyncio.run(proj.run_codegen(config))
    except Exception as exc:  # noqa: BLE001 — a codegen refusal is "undecided", not "failed"
        return CiResult(EXIT_UNDECIDED, message=f"代码生成失败：{exc}")
    # the same selection the runner uses by default: destructive (red) cases are
    # never executed, so they are not expected here either
    expected = {s.id for s in approved_specs if s.risk != "red"}
    result = proj.run_execute(config, run_id=run_id, markers="not destructive")
    verdicts, _ = proj.run_triage(result)
    proj.build_and_save_report(result, verdicts)

    if result.interrupted:
        label = {"cancelled": "取消", "timeout": "超时终止",
                 "error": "执行异常"}.get(result.interrupted, result.interrupted)
        detail = f"：{result.error_summary[:200]}" if result.error_summary else ""
        ws.append_event(pid, sid, suid, "ci", f"CI {run_id}：运行被{label}中断{detail}")
        return CiResult(EXIT_UNDECIDED, run_id=run_id, result=result,
                        message=f"无法判定：运行被{label}中断，结果不完整{detail}")

    missing = coverage_gap(result, expected)
    if missing:
        # a run that did not exercise every expected case proves nothing about
        # them; passing here would let a crashed or empty run turn green
        ws.append_event(pid, sid, suid, "ci", f"CI {run_id}：无法判定，缺少 {len(missing)} 条用例的结果")
        return CiResult(EXIT_UNDECIDED, run_id=run_id, result=result,
                        message=f"无法判定：{len(missing)} 条已通过用例没有运行结果"
                                f"（{', '.join(missing[:5])}{'…' if len(missing) > 5 else ''}）。"
                                "请检查 runs/…/pytest.log")

    previous = _previous_result(proj, run_id)
    comparison = compare(result, previous).as_dict()
    failing, known_failing = evaluate(result, approved, known, allow_flaky)
    ws.append_event(pid, sid, suid, "ci", f"CI {run_id}：失败 {len(failing)}，已知问题 {len(known_failing)}")
    code = EXIT_FAIL if failing else EXIT_PASS
    return CiResult(code, run_id=run_id, result=result, failing=failing,
                    known_issues=known_failing, comparison=comparison,
                    message="门禁通过" if code == EXIT_PASS else f"门禁失败：{len(failing)} 条用例未通过")


def coverage_gap(result: RunResult, expected: set[str]) -> list[str]:
    """Expected cases with no outcome at all in this run."""
    got = {o.spec_id for o in result.outcomes}
    return sorted(expected - got)


def _previous_result(proj, run_id: str) -> RunResult | None:
    for d in sorted(proj.runs_dir.glob("run_*"), reverse=True):
        if d.name >= run_id or not (d / "run_result.json").exists():
            continue
        return RunResult(**json.loads((d / "run_result.json").read_text(encoding="utf-8")))
    return None


def junit_xml(ci: CiResult, suite_name: str) -> str:
    """JUnit XML, the format every CI system reads. One testcase per approved
    case; a failure element is attached to each failing case."""
    result = ci.result
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name=suite_name,
                          tests=str(len(result.outcomes) if result else 0),
                          failures=str(len(ci.failing)),
                          time=f"{result.duration_s if result else 0:.3f}")
    for o in (result.outcomes if result else []):
        case = ET.SubElement(suite, "testcase", classname=suite_name, name=o.spec_id,
                             time="0")
        if o.spec_id in ci.failing:
            ET.SubElement(case, "failure", message=(o.message or "failed")[:500])
        elif o.spec_id in ci.known_issues:
            ET.SubElement(case, "skipped", message="known issue (frozen by review)")
        elif o.outcome == "flaky":
            ET.SubElement(case, "skipped", message="flaky (allowed by --allow-flaky)")
    return ET.tostring(root, encoding="unicode")


def markdown(ci: CiResult, suite_name: str) -> str:
    icon = {EXIT_PASS: "✅", EXIT_FAIL: "❌", EXIT_UNDECIDED: "⚠️"}[ci.exit_code]
    lines = [f"## {icon} WebProbe · {suite_name}", "", f"**{ci.message}**", ""]
    if ci.result is not None:
        r = ci.result
        lines += [f"- 运行：`{ci.run_id}`，通过 {r.passed} · 失败 {r.failed} · flaky {r.flaky} · {r.duration_s}s",
                  f"- 已知问题（已在评审中接受）：{len(ci.known_issues)}"]
    if ci.comparison and ci.comparison.get("has_baseline"):
        c = ci.comparison
        lines += [f"- 相对 `{c['baseline_run']}`：回归 {len(c['regressed'])} · 已修复 {len(c['fixed'])} · "
                  f"持续失败 {len(c['still_failing'])}"]
    if ci.failing:
        lines += ["", "### 未通过的用例", ""] + [f"- `{spec_id}`" for spec_id in ci.failing]
    return "\n".join(lines) + "\n"
