"""Report building (design §8) — report.json per §8.4 plus a human summary."""

from __future__ import annotations

import json
from pathlib import Path

from ..review.gate import ReviewGate
from ..schemas import (
    AppModel,
    DefectCandidate,
    ModelDiff,
    Report,
    RunResult,
    TestSpec,
    TriageVerdict,
)


def coverage_dimensions(specs: list[TestSpec], model: AppModel,
                        requirement_ids: list[str]) -> dict:
    """§8.2 — five dimensions, because any single one can be gamed."""
    active = [s for s in specs if s.status in ("active", "quarantine", "approved")]
    covered_nodes: set[str] = set()
    touched_elements: set[str] = set()
    assertion_count = 0
    for spec in active:
        for step in spec.steps:
            if step.node:
                covered_nodes.add(step.node)
            if step.element:
                touched_elements.add(step.element)
        for assertion in spec.assertions:
            if assertion.target and "." in (assertion.target or ""):
                touched_elements.add(assertion.target)
        assertion_count += len(spec.assertions)

    interactive = sum(len(n.elements) for n in model.nodes)
    req = _requirement_coverage(active, requirement_ids)
    flows_total = model.stats.get("flows_total", 0)
    flows_covered = model.stats.get("flows_covered", 0)

    return {
        "requirements": req,
        "nodes": {"covered": len(covered_nodes), "total": len(model.nodes),
                  "ratio": _ratio(len(covered_nodes), len(model.nodes))},
        "elements": {"touched": len(touched_elements), "total": interactive,
                     "ratio": _ratio(len(touched_elements), interactive)},
        "flows": {"covered": flows_covered, "total": flows_total},
        "assertion_density": round(assertion_count / len(active), 2) if active else 0.0,
    }


def _requirement_coverage(specs: list[TestSpec], requirement_ids: list[str]) -> dict:
    if not requirement_ids:
        return {"covered": 0, "total": 0, "gaps": []}
    covered = {rid for s in specs for rid in s.requirements}
    gaps = [rid for rid in requirement_ids if rid not in covered]
    return {"covered": len(covered), "total": len(requirement_ids), "gaps": gaps}


def _ratio(a: int, b: int) -> float:
    return round(a / b, 3) if b else 0.0


def build_report(run: RunResult, specs: list[TestSpec], defects: list[DefectCandidate],
                 model: AppModel, verdicts: list[TriageVerdict],
                 diff: ModelDiff | None = None,
                 previous: Report | None = None,
                 requirement_ids: list[str] | None = None) -> Report:
    gate = ReviewGate(specs=list(specs), defects=list(defects))

    p0_specs = [s for s in specs if s.priority == "P0" and s.status in ("active", "quarantine", "approved")]
    p0_failures = [v for v in verdicts
                   if v.failure.spec_id in {s.id for s in p0_specs}
                   and v.category in ("real_bug", "expectation_was_wrong")]
    critical_failures = [v for v in verdicts
                         if v.category == "real_bug" and v.failure.invariant_violations
                         and any("http_5xx" in x or "unhandled" in x for x in v.failure.invariant_violations)]
    # High-confidence real bugs and any P0/critical failure block release,
    # independent of whether the spec is active yet.
    releasable = not p0_failures and not critical_failures

    failures = []
    for verdict in verdicts:
        spec = next((s for s in specs if s.id == verdict.failure.spec_id), None)
        failures.append({
            "dedup_key": verdict.dedup_key or verdict.failure.spec_id,
            "category": verdict.category,
            "confidence": verdict.confidence,
            "affected_specs": [verdict.failure.spec_id],
            "affected_requirements": list(spec.requirements) if spec else [],
            "root_cause": verdict.root_cause,
            "evidence": [e.model_dump() for e in verdict.evidence],
            "repro_steps": [s.action for s in spec.steps] if spec else [],
            "trace": verdict.failure.trace_path,
            "suggested_fix": verdict.suggested_fix,
        })

    blockers = [f["root_cause"] for f in failures
                if f["category"] == "real_bug" and f["confidence"] == "high"]
    releasable = not p0_failures and not critical_failures and not blockers

    known_keys = set()
    if previous:
        known_keys = {f.get("dedup_key") for f in previous.failures}
    new_failures = [f for f in failures if f["dedup_key"] not in known_keys]
    known = [f for f in failures if f["dedup_key"] in known_keys]

    frozen = []
    for spec in specs:
        for a in spec.assertions:
            if a.is_frozen:
                frozen.append({
                    "defect_id": a.frozen_known_issue,
                    "spec": spec.id,
                    "assertion": a.assertion_id,
                    "reason": a.frozen_reason,
                    "expect": a.expect,
                })

    invariant_findings: dict[str, dict] = {}
    for finding in model.nodes and [f for n in model.nodes for f in n.invariant_findings]:
        entry = invariant_findings.setdefault(finding.type, {"type": finding.type, "severity": finding.severity, "count": 0, "nodes": [], "samples": []})
        entry["count"] += 1
        entry["nodes"].append(finding.node_id)
        if len(entry["samples"]) < 3:
            entry["samples"].append(finding.detail or finding.evidence)

    return Report(
        run_id=run.run_id,
        verdict={
            "releasable": releasable,
            "blockers": blockers,
        },
        summary={
            "total": len(run.outcomes), "pass": run.passed, "fail": run.failed,
            "flaky": run.flaky,
            "skipped": sum(1 for o in run.outcomes if o.outcome == "skipped"),
            "inconclusive": 0,
            "duration_s": round(run.duration_s, 1), "cost_usd": run.cost_usd,
        },
        failures=failures,
        coverage=coverage_dimensions(specs, model, requirement_ids or []),
        invariant_findings=list(invariant_findings.values()),
        frozen_known_issues=frozen,
        review_quality=gate.review_quality(),
        new_vs_known={"new_failures": [f["root_cause"] for f in new_failures],
                      "known_issues": [f["root_cause"] for f in known],
                      "fixed_since_last": []},
        model_drift={
            "nodes_added": [n.node_id for n in (diff.nodes_added if diff else [])],
            "nodes_removed": [n.node_id for n in (diff.nodes_removed if diff else [])],
            "nodes_changed": [n.node_id for n in (diff.nodes_changed if diff else [])],
            "selector_changes": [f"{c.node_id}.{c.element_id}: {c.old_best} → {c.new_best}"
                                 for c in (diff.selector_changes if diff else [])],
        },
        trend=[],
    )


def write_report(report: Report, run_dir: Path) -> Path:
    path = run_dir / "report.json"
    path.write_text(json.dumps(report.model_dump(), indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def human_summary(report: Report) -> str:
    lines = [
        f"Run {report.run_id} — {'✓ 可发版' if report.verdict.get('releasable') else '✗ 存在阻塞项'}",
        f"  通过 {report.summary.get('pass')}/{report.summary.get('total')}"
        f" · 失败 {report.summary.get('fail')} · flaky {report.summary.get('flaky')}"
        f" · 时长 {report.summary.get('duration_s')}s · 成本 ${report.summary.get('cost_usd')}",
    ]
    if report.frozen_known_issues:
        lines.append(f"  已知问题基线(单独成节,不计入功能正常): {len(report.frozen_known_issues)} 条")
    for failure in report.failures:
        lines.append(f"  ✗ [{failure['category']}/{failure['confidence']}] {failure['root_cause'][:100]}")
    cov = report.coverage
    lines.append(
        f"  覆盖率: 需求 {cov['requirements']['covered']}/{cov['requirements']['total']}"
        f" · 节点 {cov['nodes']['covered']}/{cov['nodes']['total']}"
        f" · 元素 {cov['elements']['touched']}/{cov['elements']['total']}"
        f" · 断言密度 {cov['assertion_density']}"
    )
    if report.coverage["requirements"]["gaps"]:
        lines.append(f"  需求覆盖缺口: {', '.join(report.coverage['requirements']['gaps'])}")
    return "\n".join(lines)
