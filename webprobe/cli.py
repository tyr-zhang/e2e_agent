"""WebProbe CLI — the whole pipeline from one command surface.

    webprobe init        scaffold a project (copy default configs)
    webprobe explore     L1: explore the target into an AppModel
    webprobe plan        L2: generate TestSpecs + defect candidates
    webprobe review      the review gate: lanes / fill / approve / defects …
    webprobe codegen     L3: generate pytest-playwright code (guarded)
    webprobe run         execute the suite (zero LLM cost) + rerun/flaky
    webprobe triage      root-cause attribution (+ selector self-healing)
    webprobe report      build report.json + human summary
    webprobe demo        the full showcase against the bundled demo app
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import typer

from webprobe.project import Project

app = typer.Typer(no_args_is_help=True, add_completion=False,
                  help="WebProbe — explore → plan → review → codegen → run → triage.")

PROJECT_OPTION = typer.Option(Path("."), "--project", "-p", help="项目目录")
BASE_URL_OPTION = typer.Option(None, "--base-url", help="覆盖 targets.yaml 的 base_url")


def _project(root: Path) -> Project:
    if not (root / "config").exists():
        typer.secho(f"{root} 不是 webprobe 项目（缺 config/）。先运行 webprobe init。",
                    fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    return Project(root)


@app.command()
def init(root: Path = PROJECT_OPTION, demo: bool = typer.Option(
        False, "--demo", help="附带演示需求与关键路径")):
    """初始化项目目录结构（拷贝默认配置）。"""
    Project.init(root, with_demo_requirements=demo)
    typer.secho(f"✓ 项目已初始化: {root}", fg=typer.colors.GREEN)


@app.command()
def explore(project: Path = PROJECT_OPTION, base_url: str = BASE_URL_OPTION):
    """阶段①：探索站点并构建 AppModel (L1)。"""
    proj = _project(project)
    config = proj.load_config(base_url)
    os.environ.setdefault("WEBPROBE_DEMO_CUSTOMER_PASSWORD", "customer123")
    os.environ.setdefault("WEBPROBE_DEMO_ADMIN_PASSWORD", "admin123")

    from webprobe.explore.browser import ExploreBrowser
    from webprobe.explore.orchestrator import explore as run_explore
    from webprobe.safety.danger import DangerEngine

    async def main() -> None:
        danger = DangerEngine(config.danger)
        async with ExploreBrowser(config.target, danger,
                                  snapshots_dir=proj.snapshots_dir) as browser:
            model = await run_explore(config, browser,
                                      requirements_texts=[r["text"] for r in proj.requirements()])
        proj.save_model(model)
        typer.secho(f"✓ 探索完成: {model.stats}", fg=typer.colors.GREEN)

    asyncio.run(main())


@app.command()
def plan(project: Path = PROJECT_OPTION, base_url: str = BASE_URL_OPTION):
    """阶段②：从 AppModel + 需求生成 TestSpec (L2) + 缺陷候选。"""
    proj = _project(project)
    config = proj.load_config(base_url)
    specs, defects, notes = asyncio.run(proj.run_plan(config))
    typer.secho(f"✓ 规划完成: {len(specs)} 条用例, {len(defects)} 条缺陷候选", fg=typer.colors.GREEN)
    for note in notes[:10]:
        typer.echo(f"  · {note}")


review_app = typer.Typer(no_args_is_help=True, help="审核闸门（§4.3）")
app.add_typer(review_app, name="review")


@review_app.command("lanes")
def review_lanes(project: Path = PROJECT_OPTION):
    """按断言来源分泳道查看待评审用例。"""
    gate = _project(project).gate()
    if gate.defects_pending():
        typer.secho(f"⛔ 缺陷队列未清空（{len(gate.defects_pending())} 条），用例评审锁定。"
                    " 先处理: webprobe review defects", fg=typer.colors.YELLOW)
    lanes = gate.lanes()
    for lane, label in (("A", "可批量通过"), ("B", "需填写期望值 ⚠"), ("C", "needs_review")):
        typer.echo(f"泳道 {lane} ({label}): {len(lanes[lane])} 条")
        for item in lanes[lane][:20]:
            typer.echo(f"  {item['id']}  {item.get('observed_total', 0)} observed  lane={item['lane']}")


@review_app.command("defects")
def review_defects(project: Path = PROJECT_OPTION):
    """缺陷候选队列（必须先清空才开放用例评审）。"""
    gate = _project(project).gate()
    for defect in gate.defects:
        status = "待裁决" if defect.status == "candidate" else defect.status
        typer.echo(f"{defect.id} [{status}] {defect.title[:80]}")
        typer.echo(f"    证据: {defect.evidence[:100]}")


@review_app.command("resolve")
def review_resolve(defect_id: str, action: str, reason: str = "",
                    by: str = "reviewer", project: Path = PROJECT_OPTION):
    """裁决缺陷: confirm | wont-fix | false-positive。"""
    proj, gate = _project(project), None
    gate = proj.gate()
    gate.resolve_defect(defect_id, action, reason, by)
    proj.save_gate_state(gate)
    typer.secho(f"✓ {defect_id} → {action}", fg=typer.colors.GREEN)


@review_app.command("fill")
def review_fill(spec_id: str, assertion_id: str, expect: str,
                by: str = "reviewer", project: Path = PROJECT_OPTION):
    """为 observed 断言填写期望值（泳道 B 的核心动作）。"""
    proj = _project(project)
    gate = proj.gate()
    gate.fill_expectation(spec_id, assertion_id, expect, by)
    proj.save_gate_state(gate)
    typer.secho(f"✓ {assertion_id} 期望值已填写", fg=typer.colors.GREEN)


@review_app.command("approve")
def review_approve(spec_id: str, by: str = "reviewer",
                   dwell_ms: int = typer.Option(0, help="审核耗时(毫秒)，用于审核质量统计"),
                   project: Path = PROJECT_OPTION):
    """通过单条用例（含未填 observed 断言会被拒绝）。"""
    proj = _project(project)
    gate = proj.gate()
    gate.approve(spec_id, by, dwell_ms)
    proj.save_gate_state(gate)
    typer.secho(f"✓ {spec_id} approved", fg=typer.colors.GREEN)


@review_app.command("batch-approve")
def review_batch(by: str = "batch", project: Path = PROJECT_OPTION):
    """批量通过泳道 A（含未填 observed 的批次会被整体拒绝）。"""
    proj = _project(project)
    gate = proj.gate()
    lane_a = [s["id"] for s in gate.lanes()["A"]]
    if not lane_a:
        typer.echo("泳道 A 为空")
        return
    gate.batch_approve(lane_a, by)
    proj.save_gate_state(gate)
    typer.secho(f"✓ 批量通过 {len(lane_a)} 条（泳道 A）", fg=typer.colors.GREEN)


@review_app.command("reject")
def review_reject(spec_id: str, reason: str, project: Path = PROJECT_OPTION):
    proj = _project(project)
    gate = proj.gate()
    gate.reject(spec_id, reason)
    proj.save_gate_state(gate)
    typer.secho(f"✓ {spec_id} rejected", fg=typer.colors.GREEN)


@review_app.command("raise-defect")
def review_raise(spec_id: str, reason: str, project: Path = PROJECT_OPTION):
    """结论是"需求对、应用错"：提缺陷，不生成测试。"""
    proj = _project(project)
    gate = proj.gate()
    defect = gate.raise_defect(spec_id, reason)
    proj.save_gate_state(gate)
    typer.secho(f"✓ 已提缺陷 {defect.id}", fg=typer.colors.GREEN)


@review_app.command("quality")
def review_quality(project: Path = PROJECT_OPTION):
    """审核质量指标（低可信基线占比等）。"""
    quality = _project(project).gate().review_quality()
    typer.echo(json.dumps(quality, ensure_ascii=False, indent=2))


@app.command()
def codegen(project: Path = PROJECT_OPTION, base_url: str = BASE_URL_OPTION,
            spec_ids: list[str] = typer.Option(None, "--spec",  # noqa: B008
                                               help="只生成指定用例")):
    """阶段④：L3 代码生成（四道 guardrail 全过才落盘）。"""
    proj = _project(project)
    config = proj.load_config(base_url)
    written = asyncio.run(proj.run_codegen(config, spec_ids))
    typer.secho(f"✓ 生成 {len(written)} 个测试文件", fg=typer.colors.GREEN)
    for path in written:
        typer.echo(f"  {path}")


@app.command()
def run(project: Path = PROJECT_OPTION, base_url: str = BASE_URL_OPTION,
        markers: str = typer.Option("not destructive", "--markers", "-m")):
    """阶段⑤：执行（零 token）→ 重跑 2 次判定 flaky。"""
    proj = _project(project)
    config = proj.load_config(base_url)
    result = proj.run_execute(config, markers=markers)
    typer.echo(f"通过 {result.passed} / 失败 {result.failed} / flaky {result.flaky}"
               f" · {result.duration_s}s")
    for outcome in result.outcomes:
        if outcome.outcome != "passed":
            typer.secho(f"  ✗ {outcome.spec_id} [{outcome.outcome}] "
                        f"{outcome.message[:120]}", fg=typer.colors.RED)


@app.command()
def triage(project: Path = PROJECT_OPTION, base_url: str = BASE_URL_OPTION):
    """阶段⑥：失败归因（去重 → 分类 → 自愈 → 翻案通道）。"""
    proj = _project(project)
    latest = sorted(proj.runs_dir.glob("run_*"))[-1]
    run_result = _load_run_result(latest / "run_result.json")
    verdicts, _ = proj.run_triage(run_result)
    patches = proj.run_heal(verdicts)
    for verdict in verdicts:
        typer.echo(f"[{verdict.category}/{verdict.confidence}] {verdict.root_cause[:100]}")
    for patch in patches:
        typer.secho(f"  🩹 自愈补丁: {patch.element_ref} {patch.old_locator} → {patch.new_locator}",
                    fg=typer.colors.CYAN)


@app.command()
def report(project: Path = PROJECT_OPTION):
    """阶段⑦：构建 report.json + 人类可读摘要。"""
    proj = _project(project)
    latest = sorted(proj.runs_dir.glob("run_*"))[-1]
    run_result = _load_run_result(latest / "run_result.json")
    verdicts = []
    verdicts_path = latest / "verdicts.json"
    if verdicts_path.exists():
        from webprobe.schemas import TriageVerdict

        verdicts = [TriageVerdict(**v) for v in json.loads(verdicts_path.read_text())]
    rep = proj.build_and_save_report(run_result, verdicts, previous=proj.latest_report())
    from webprobe.report.builder import human_summary

    typer.echo(human_summary(rep))


def _load_run_result(path: Path):
    from webprobe.schemas import RunResult

    return RunResult(**json.loads(path.read_text(encoding="utf-8")))


@app.command()
def demo(project: Path = typer.Option(Path("demo_out"), "--project", help="演示项目输出目录"),  # noqa: B008
         port: int = typer.Option(None, "--port", help="固定演示端口")):
    """端到端演示：对内置演示站点跑完整流水线（审核决策为脚本化演示）。"""
    from webprobe.demo import run_demo

    run_demo(project, port)


@app.command()
def ci(workspace: Path = typer.Option(Path("workspace"), "--workspace", "-w"),  # noqa: B008
       project_id: str = typer.Option(..., "--project-id", help="项目 ID"),  # noqa: B008
       site_id: str = typer.Option(..., "--site-id", help="站点 ID"),  # noqa: B008
       suite_id: str = typer.Option(..., "--suite-id", help="案例集 ID"),  # noqa: B008
       environment: str | None = typer.Option(None, "--environment", "-e",  # noqa: B008
                                              help="环境名，默认使用案例集所选环境"),
       allow_flaky: bool = typer.Option(False, "--allow-flaky", help="flaky 不计为失败"),  # noqa: B008
       junit: Path | None = typer.Option(None, "--junit", help="写出 JUnit XML"),  # noqa: B008
       summary: Path | None = typer.Option(None, "--summary",  # noqa: B008
                                           help="写出 Markdown 摘要（如 GITHUB_STEP_SUMMARY）")):
    """无人值守门禁：生成 → 运行 → 归因 → 报告，按结果返回退出码（0 通过 / 1 失败 / 2 无法判定）。"""
    from webprobe.ci import EXIT_UNDECIDED, junit_xml, markdown, run_ci
    from webprobe.workspace import Workspace

    ws = Workspace(workspace)
    try:
        suite_name = ws.get_suite(project_id, site_id, suite_id)["name"]
    except Exception as exc:  # noqa: BLE001 — any missing id is "undecided"
        typer.secho(f"无法找到案例集：{exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(EXIT_UNDECIDED) from exc
    result = run_ci(ws, project_id, site_id, suite_id, environment, allow_flaky)
    typer.echo(result.message)
    if result.result is not None:
        typer.echo(f"运行 {result.run_id}：通过 {result.result.passed} · 失败 {result.result.failed} "
                   f"· flaky {result.result.flaky} · 已知问题 {len(result.known_issues)}")
        for spec_id in result.failing:
            typer.secho(f"  ✗ {spec_id}", fg=typer.colors.RED)
    if junit is not None:
        junit.write_text(junit_xml(result, suite_name), encoding="utf-8")
    if summary is not None:
        summary.write_text(markdown(result, suite_name), encoding="utf-8")
    raise typer.Exit(result.exit_code)


@app.command()
def ui(workspace: Path = typer.Option(Path("workspace"), "--workspace", "-w",  # noqa: B008
                                      help="工作区目录（项目 / 站点 / 案例集）"),
       host: str = typer.Option("127.0.0.1", "--host", help="默认仅本机访问"),
       port: int = typer.Option(8765, "--port")):
    """启动管理界面：项目 → 站点 → 案例集（AI 探索生成用例，人工维护与运行）。"""
    import uvicorn

    from webprobe.web import create_app

    typer.secho(f"WebProbe UI: http://{host}:{port}  (工作区: {workspace.resolve()})",
                fg=typer.colors.GREEN)
    uvicorn.run(create_app(workspace), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    app()
