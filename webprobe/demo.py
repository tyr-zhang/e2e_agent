"""The `webprobe demo` command — the full pipeline against the bundled demo
app with scripted review decisions, printed as a narrated walk-through."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import typer

from demo_target.serve import DemoServer
from webprobe.explore.browser import ExploreBrowser
from webprobe.explore.orchestrator import explore as run_explore
from webprobe.project import Project
from webprobe.report.builder import human_summary
from webprobe.safety.danger import DangerEngine

DEMO_FLAGS = {
    "console-error", "http-5xx", "raw-placeholder", "negative-total",
    "coupon-hint", "required-bypass", "privilege-leak",
}


def run_demo(project_root: Path, port: int | None = None) -> None:
    os.environ.setdefault("WEBPROBE_DEMO_CUSTOMER_PASSWORD", "customer123")
    os.environ.setdefault("WEBPROBE_DEMO_ADMIN_PASSWORD", "admin123")
    project_root.mkdir(parents=True, exist_ok=True)
    proj = Project.init(project_root, with_demo_requirements=True)

    def beat(title: str) -> None:
        typer.secho(f"\n▶ {title}", fg=typer.colors.CYAN, bold=True)

    with DemoServer(flags=DEMO_FLAGS, port=port) as server:
        beat(f"① 探索与建模 (L1) — 靶站点 {server.base_url}，缺陷旗标: {sorted(DEMO_FLAGS)}")
        config = proj.load_config(server.base_url)
        config.explore_policy.budget.max_nodes = 25
        config.explore_policy.budget.max_seconds = 240

        async def _explore():
            danger = DangerEngine(config.danger)
            async with ExploreBrowser(config.target, danger,
                                      snapshots_dir=proj.snapshots_dir) as browser:
                return await run_explore(
                    config, browser,
                    requirements_texts=[r["text"] for r in proj.requirements()])

        model = asyncio.run(_explore())
        proj.save_model(model)
        typer.echo(f"  节点 {model.stats['nodes']} · 拦截危险操作 {model.stats['blocked_actions']} · "
                   f"发现 {model.stats['invariant_findings']} · testid 缺口 {model.stats['testid_gaps']}")
        for node in model.nodes:
            marks = []
            if node.invariant_findings:
                marks.append(f"⚠ {len(node.invariant_findings)} 发现")
            if node.requires_role:
                marks.append(f"需 {node.requires_role}")
            typer.echo(f"  · {node.node_id:<22} {node.url_template:<18} {' '.join(marks)}")

        beat("② 用例规划 (L2) + 缺陷候选队列")
        specs, defects, _notes = asyncio.run(proj.run_plan(config))
        sources = {}
        for spec in specs:
            for assertion in spec.assertions:
                sources[assertion.source.split(":")[0]] = sources.get(
                    assertion.source.split(":")[0], 0) + 1
        typer.echo(f"  {len(specs)} 条用例 · 断言来源分布 {sources}")
        typer.echo(f"  缺陷候选 {len(defects)} 条（须先清空才开放评审）:")
        for defect in defects:
            typer.echo(f"    {defect.id} {defect.title[:60]}")

        beat("③ 审核闸门 — 缺陷裁决 → 冻结 → 泳道审批")
        gate = proj.gate()
        for defect in list(gate.defects_pending()):
            gate.resolve_defect(defect.id, "confirm", by="demo")
        hint_spec = next((s for s in gate.specs if any(
            "hint" in (a.target or "") for a in s.observed_assertions())), None)
        if hint_spec is not None:
            frozen_defect = gate.raise_defect(
                hint_spec.id, "优惠券超额提示文案不准确，但不影响流程，排期 v2.4 修复")
            gate.resolve_defect(frozen_defect.id, "wont-fix",
                                "文案不准确但不影响流程，排期在 v2.4 修复", by="demo")
            typer.echo(f"  {frozen_defect.id} won't-fix → 对应 observed 断言冻结"
                       f"(expect=观察值, 带标记, 报告单列)")
        for spec in gate.specs:
            for assertion in spec.unfilled_observed():
                gate.fill_expectation(spec.id, assertion.assertion_id,
                                      assertion.observed or "当前行为", by="demo")
        lane_a = [s["id"] for s in gate.lanes()["A"]]
        if lane_a:
            gate.batch_approve(lane_a, by="demo-batch")
        for spec in gate.specs:
            if spec.status in ("draft", "needs_review"):
                gate.approve(spec.id, by="demo", dwell_ms=42000)
        proj.save_gate_state(gate)
        typer.echo(f"  批量通过泳道 A {len(lane_a)} 条 · 单独通过 {len(specs) - len(lane_a)} 条")

        beat("④ 代码生成 (L3) — 四道 guardrail")
        written = asyncio.run(proj.run_codegen(config))
        typer.echo(f"  生成 {len(written)} 个测试文件 + conftest + _generated.lock")

        beat("⑤ 执行 — 零 token · 不变量免费挂载")
        result = proj.run_execute(config, run_id="run_demo")
        typer.echo(f"  通过 {result.passed} · 失败 {result.failed} · flaky {result.flaky}"
                   f" · {result.duration_s}s · 成本 $0")
        for outcome in result.outcomes:
            if outcome.outcome != "passed":
                typer.secho(f"    ✗ {outcome.spec_id} [{outcome.outcome}] "
                            f"{outcome.message[:90]}", fg=typer.colors.RED)

        beat("⑥ 失败归因 (Triage)")
        verdicts, _ = proj.run_triage(result)
        for verdict in verdicts:
            typer.echo(f"  [{verdict.category}/{verdict.confidence}] {verdict.root_cause[:90]}")

        beat("⑦ 报告 (report.json)")
        report = proj.build_and_save_report(result, verdicts)
        typer.echo(human_summary(report))
        typer.echo(f"\n产物目录: {proj.root}")
        typer.secho("✓ 演示完成。完整含自愈/翻案通道的流程见 tests/e2e/test_pipeline.py",
                    fg=typer.colors.GREEN)
