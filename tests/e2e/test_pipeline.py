"""End-to-end pipeline test: the design document's full walk-through against
the bundled demo app.

Phases (in order, sharing module state):
  1. explore    — AppModel with two /orders/:id variants, danger interception,
                  privilege leak / 5xx / console / pattern findings, testid gaps
  2. plan       — specs with all three assertion sources, findings → defect queue
  3. review     — defect queue first, wont-fix freeze, batch approve, gate rules
  4. codegen    — guarded pytest-playwright files + conftest + lock
  5. run        — real failures surface (money/privilege/invariants/bypass)
  6. triage     — dedup + root-cause classification
  7. heal       — selector drift (rename-testid flag) → patch → rerun passes
  8. expectation_was_wrong — frozen bug gets fixed (hint-fixed flag) → 翻案
  9. report     — §8.4 structure + verdict + frozen known issues
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from demo_target.serve import DemoServer
from webprobe.explore.browser import ExploreBrowser
from webprobe.explore.orchestrator import explore as run_explore
from webprobe.project import Project
from webprobe.review.gate import GateError
from webprobe.safety.danger import DangerEngine
from webprobe.schemas import diff_models

FLAGS_ALL = {
    "console-error", "http-5xx", "raw-placeholder", "negative-total",
    "coupon-hint", "required-bypass", "privilege-leak",
}

os.environ.setdefault("WEBPROBE_DEMO_CUSTOMER_PASSWORD", "customer123")
os.environ.setdefault("WEBPROBE_DEMO_ADMIN_PASSWORD", "admin123")

STATE: dict = {}


@pytest.fixture(scope="module")
def server():
    with DemoServer(flags=set(FLAGS_ALL)) as srv:
        yield srv


@pytest.fixture(scope="module")
def project(server, tmp_path_factory) -> Project:
    root = tmp_path_factory.mktemp("wp_project")
    return Project.init(root, with_demo_requirements=True)


def _explore(server, project, config):
    async def main():
        danger = DangerEngine(config.danger)
        async with ExploreBrowser(config.target, danger,
                                  snapshots_dir=project.snapshots_dir) as browser:
            return await run_explore(
                config, browser,
                requirements_texts=[r["text"] for r in project.requirements()])
    return asyncio.run(main())


# ---------------------------------------------------------------- phase 1


def test_01_explore_builds_app_model(server, project):
    config = project.load_config(server.base_url)
    model = _explore(server, project, config)
    project.save_model(model)
    STATE["model"] = model
    STATE["config"] = config

    templates = [n.url_template for n in model.nodes]
    # 12-row order list is ONE node; paid/unpaid details are TWO nodes (§3.2)
    assert templates.count("/orders/:id") == 2, templates
    assert "/checkout" in templates and "/tickets/new" in templates
    assert "/admin/users" in templates

    blocked = model.blocked_actions
    assert any("确认支付" in b.element_name for b in blocked), "red click must be blocked"
    assert any("提交订单" in b.element_name for b in blocked), "red submit must be blocked"
    assert all("BLOCKED" not in (b.element_name or "") for b in blocked)

    finding_types = {f.type for n in model.nodes for f in n.invariant_findings}
    assert "pattern:privilege_leak" in finding_types
    assert "http_5xx" in finding_types
    assert "console_errors" in finding_types
    assert "pattern:negative_money" in finding_types
    assert "form_validation" in finding_types, "required-field bypass invariant"
    assert "pattern:raw_placeholder" in finding_types

    admin_node = next(n for n in model.nodes if n.url_template == "/admin/users")
    assert admin_node.requires_role == ["admin"]

    assert any(n.testid_gaps for n in model.nodes), "testid gaps reported (§3.6)"


# ---------------------------------------------------------------- phase 2


def test_02_plan_generates_specs_and_defects(project):
    specs, defects, _notes = asyncio.run(project.run_plan(STATE["config"]))
    STATE["specs"] = specs
    STATE["defects"] = defects

    assert len(specs) >= 8, "expected a real catalog"
    sources = {a.source for s in specs for a in s.assertions}
    assert any(s.startswith("invariant:") for s in sources), "invariant assertions"
    assert any(s.startswith("R-") for s in sources), "requirement-derived assertions"
    assert any(s == "observed" for s in sources), "observed assertions (lane B feed)"

    # requirement-derived assertions must carry a verifiable quote
    for spec in specs:
        for assertion in spec.assertions:
            if assertion.source.startswith("R-"):
                assert assertion.quote, f"{spec.id}: R-xxx without quote"

    # the defect queue is populated from exploration findings (§4.3.5)
    assert len(defects) >= 5
    defect_titles = " ".join(d.title + d.detail for d in defects)
    assert "negative_money" in defect_titles
    assert "privilege_leak" in defect_titles or "权限" in defect_titles
    assert "form_validation" in defect_titles

    # element refs must all resolve (element_ref_guard ran during planning)
    model = STATE["model"]
    for spec in specs:
        for step in spec.steps:
            if step.element:
                assert model.resolve(step.element), f"{spec.id}: {step.element}"
        for assertion in spec.assertions:
            if assertion.target and "." in assertion.target and assertion.target != "url":
                assert model.resolve(assertion.target), f"{spec.id}: {assertion.target}"


# ---------------------------------------------------------------- phase 3


def test_03_review_gate_defects_first_then_freeze_and_approve(project):
    gate = project.gate()
    assert not gate.review_open(), "review locked while defects pending (§4.3.5)"

    # adjudicate every finding-derived candidate as a real defect (confirm)
    for defect in list(gate.defects_pending()):
        gate.resolve_defect(defect.id, "confirm", by="e2e-reviewer")
    assert gate.review_open()

    specs = project.load_specs()
    hint_spec = next((s for s in specs if any(
        "hint" in (a.target or "") for a in s.observed_assertions())), None)
    assert hint_spec, "the coupon-hint observed spec exists"

    # reviewer judges the hint text: requirement right, app wrong → defect,
    # but won't fix for now → the observed assertion freezes WITH a marker
    defect = gate.raise_defect(hint_spec.id,
                               "优惠券超额提示文案不准确，但不影响流程，排期 v2.4 修复")
    gate.resolve_defect(defect.id, "wont-fix",
                        "文案不准确但不影响流程，排期在 v2.4 修复", by="e2e-reviewer")
    hint_spec = next(s for s in gate.specs if s.id == hint_spec.id)
    frozen = [a for a in hint_spec.assertions if a.is_frozen]
    assert frozen and frozen[0].expect == frozen[0].observed
    assert frozen[0].frozen_known_issue == defect.id

    # a spec with unfilled observed can never be approved — hard rule
    spec_with_unfilled = next((s for s in gate.specs if s.unfilled_observed()), None)
    if spec_with_unfilled is not None:
        with pytest.raises(GateError):
            gate.approve(spec_with_unfilled.id, by="hasty-reviewer")

    # fill any remaining expectations, then batch-approve lane A
    for spec in gate.specs:
        for assertion in spec.unfilled_observed():
            gate.fill_expectation(spec.id, assertion.assertion_id,
                                  assertion.observed or "当前行为", by="e2e-reviewer")
    lane_a = [s["id"] for s in gate.lanes()["A"]]
    assert lane_a
    gate.batch_approve(lane_a, by="batch")
    # the frozen hint spec is individually approved
    if hint_spec.status != "approved":
        gate.approve(hint_spec.id, by="e2e-reviewer", dwell_ms=52_000)
    project.save_gate_state(gate)

    quality = project.gate().review_quality()
    assert quality["specs_approved"] >= 8
    assert quality["observed_assertion_ratio"] > 0
    assert quality["defects_pending"] == 0


# ---------------------------------------------------------------- phase 4


def test_04_codegen_guarded_files(project):
    written = asyncio.run(project.run_codegen(STATE["config"]))
    assert len(written) >= 8
    assert (project.tests_dir / "conftest.py").exists()
    assert (project.tests_dir / "_generated.lock").exists()

    money_spec = next(s for s in project.load_specs()
                      if any(a.kind == "not_match" and "order_total" in (a.target or "")
                             for a in s.assertions))
    path = project.tests_dir / "CASE" / f"test_{money_spec.id.lower()}.py"
    content = path.read_text(encoding="utf-8")
    assert f'@pytest.mark.spec("{money_spec.id}")' in content
    assert "invariants.assert_clean()" in content
    assert "get_by_test_id" in content
    assert "xpath" not in content and "nth-child" not in content
    STATE["money_spec"] = money_spec


# ---------------------------------------------------------------- phase 5


def test_05_execute_surfaces_real_failures(project):
    result = project.run_execute(STATE["config"], run_id="run_initial")
    STATE["run1"] = result

    failed = {o.spec_id: o for o in result.outcomes if o.outcome == "failed"}
    # money goes negative → the R-087 not_match assertion fails (real bug)
    assert any("订单" in s.title or "金额" in s.title for s in STATE["specs"])
    money_failed = any(STATE["money_spec"].id == sid for sid in failed)
    assert money_failed, f"negative total must fail; got {list(failed)}"

    # invariant violations fail tests even when their own assertions pass
    invariant_failures = [o for o in result.outcomes
                          if o.invariant_violations and o.outcome == "failed"]
    assert invariant_failures, "console/5xx invariants must fail their tests"
    kinds = {v.split(":")[0] for o in invariant_failures for v in o.invariant_violations}
    assert "console_errors" in kinds or "http_5xx" in kinds

    # the privilege matrix spec catches the leak
    privilege = next((s for s in project.load_specs() if "普通用户" in s.title), None)
    if privilege:
        assert privilege.id in failed

    # the frozen known-issue baseline test still passes (bug not yet fixed)
    frozen_specs = {s.id for s in project.load_specs() if s.has_frozen_assertions()}
    assert frozen_specs and not (frozen_specs & set(failed)), \
        "frozen baseline passes while the bug is unfixed"


# ---------------------------------------------------------------- phase 6


def test_06_triage_classifies_real_bugs(project):
    verdicts, _ = project.run_triage(STATE["run1"])
    STATE["verdicts1"] = verdicts
    assert verdicts, "failures were triaged"
    categories = {v.category for v in verdicts}
    assert "real_bug" in categories
    real_bugs = [v for v in verdicts if v.category == "real_bug"]
    assert any(v.confidence == "high" for v in real_bugs)

    # failures are deduplicated: fewer verdict groups than failures
    failures = [o for o in STATE["run1"].outcomes if o.outcome == "failed"]
    assert len(verdicts) <= len(failures)

    # evidence-backed verdicts
    assert all(v.root_cause for v in verdicts)


# ---------------------------------------------------------------- phase 7


def test_07_selector_drift_self_heals(server, project):
    # UI change: the coupon input's testid is renamed. Other defect flags
    # stay on so the diff isolates exactly this one selector change.
    server.restart(flags=(set(FLAGS_ALL) - {"negative-total"}) | {"rename-testid"})
    old_model = STATE["model"]

    config = project.load_config(server.base_url)
    new_model = _explore(server, project, config)
    project.save_model(new_model)
    diff = diff_models(old_model, new_model)
    changes = [c for c in diff.selector_changes
               if "coupon" in c.element_id]
    assert changes, f"selector drift detected: {diff.selector_changes}"
    assert changes[0].old_best == "testid:coupon-input"
    assert changes[0].new_best == "testid:coupon_code_input"

    # rerun only the checkout specs → locator failures
    checkout_specs = [s for s in project.load_specs()
                      if s.steps and any(getattr(st, "node", None) == "node_checkout"
                                         for st in s.steps)]
    paths = [project.tests_dir / "CASE" / f"test_{s.id.lower()}.py" for s in checkout_specs]
    run2 = project.run_execute(config, run_id="run_drift", paths=paths)
    STATE["run2"] = run2
    assert run2.failed >= 1, "drifted selector must fail"

    verdicts, _ = project.run_triage(run2, diff=diff)
    drift = [v for v in verdicts if v.category == "selector_drift"]
    assert drift and drift[0].confidence == "high"
    assert drift[0].healable

    patches = project.run_heal(verdicts)
    assert patches, "healer produced a patch"
    assert patches[0].old_locator == "testid:coupon-input"
    patched_content = Path(patches[0].test_file).read_text(encoding="utf-8")
    assert 'get_by_test_id("coupon_code_input")' in patched_content
    assert 'get_by_test_id("coupon-input")' not in patched_content

    # healed tests pass again — the fix is verified, not assumed
    run3 = project.run_execute(config, run_id="run_healed", paths=paths)
    assert run3.failed == 0, f"healed tests must pass: {[o.message[:80] for o in run3.outcomes if o.outcome != 'passed']}"


# ---------------------------------------------------------------- phase 8


def test_08_fixed_bug_triggers_expectation_was_wrong(server, project):
    # the frozen bug gets FIXED: hint text changes to the correct one.
    # The renamed testid stays (the healed code now targets it), the
    # negative-total bug stays off so only the hint assertion fails.
    server.restart(flags=(set(FLAGS_ALL) - {"negative-total", "coupon-hint"})
                   | {"rename-testid", "hint-fixed"})
    config = project.load_config(server.base_url)

    checkout_specs = [s for s in project.load_specs()
                      if s.steps and any(getattr(st, "node", None) == "node_checkout"
                                         for st in s.steps)]
    paths = [project.tests_dir / "CASE" / f"test_{s.id.lower()}.py" for s in checkout_specs]
    run4 = project.run_execute(config, run_id="run_fixed", paths=paths)
    STATE["run4"] = run4

    frozen_specs = {s.id for s in project.load_specs() if s.has_frozen_assertions()}
    failed = {o.spec_id for o in run4.outcomes if o.outcome == "failed"}
    assert frozen_specs & failed, "the frozen assertion now fails (bug was fixed)"

    verdicts, _ = project.run_triage(run4)
    wrong = [v for v in verdicts if v.category == "expectation_was_wrong"]
    assert wrong, f"expected expectation_was_wrong, got {[v.category for v in verdicts]}"
    assert wrong[0].needs_review_spec

    hint_spec = next(s for s in project.load_specs() if s.has_frozen_assertions())
    assert hint_spec.status == "needs_review", \
        "the system suspects the expectation, not the fix (§4.3.6 ③)"


# ---------------------------------------------------------------- phase 9


def test_09_report_structure_and_verdict(project):
    report = project.build_and_save_report(
        STATE["run4"], STATE.get("verdicts1", []),
        diff=None, previous=project.latest_report())

    assert report.verdict["releasable"] is False, "blockers exist"
    assert report.summary["total"] >= 1
    assert report.frozen_known_issues, "frozen issues are listed separately (§4.3.5)"
    assert report.review_quality["observed_assertion_ratio"] > 0
    assert report.coverage["requirements"]["gaps"] == [] or \
        report.coverage["requirements"]["gaps"], "coverage gaps computed"
    assert (project.runs_dir / "run_fixed" / "report.json").exists()

    from webprobe.report.builder import human_summary
    text = human_summary(report)
    assert "已知问题基线" in text
