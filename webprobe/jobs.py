"""Background jobs for a 案例集: explore+plan, and codegen+run.

One job per suite at a time. Status lives in suite.yaml so it survives restarts;
a suite marked busy with no live thread (server restarted mid-job) is reconciled
to `error` on the next read.
"""

from __future__ import annotations

import asyncio
import threading
import traceback
from collections.abc import Callable
from datetime import UTC, datetime

from . import heal
from .execute.process import request_cancel
from .explore.browser import ExploreBrowser
from .explore.orchestrator import explore as run_explore
from .safety.danger import DangerEngine
from .suggest import suggest_all
from .workspace import BUSY, InvalidInput, Workspace


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._cancel: set[str] = set()

    def is_running(self, key: str) -> bool:
        with self._lock:
            thread = self._threads.get(key)
            return thread is not None and thread.is_alive()

    def submit(self, key: str, fn: Callable[[], None]) -> bool:
        with self._lock:
            thread = self._threads.get(key)
            if thread is not None and thread.is_alive():
                return False
            self._cancel.discard(key)
            thread = threading.Thread(target=fn, name=f"webprobe-{key}", daemon=True)
            self._threads[key] = thread
            thread.start()
            return True

    def request_cancel(self, key: str) -> bool:
        """Ask a running job to stop at its next safe point. Returns False if
        nothing is running under that key."""
        with self._lock:
            thread = self._threads.get(key)
            if thread is None or not thread.is_alive():
                return False
            self._cancel.add(key)
            return True

    def cancel_requested(self, key: str) -> bool:
        with self._lock:
            return key in self._cancel


def _key(pid: str, sid: str, suid: str) -> str:
    return f"{pid}/{sid}/{suid}"


def reconcile(ws: Workspace, jobs: JobManager, pid: str, sid: str, suid: str) -> dict:
    meta = ws.get_suite(pid, sid, suid)
    if meta["status"] in BUSY and not jobs.is_running(_key(pid, sid, suid)):
        meta = ws.set_suite_state(pid, sid, suid, status="error",
                                  message="任务已中断（服务重启或异常退出），请重新启动")
    return meta


def _select_environment(ws: Workspace, pid: str, sid: str, suid: str,
                        environment: str | None) -> None:
    """Record the environment a run or exploration targets, if one is given, and
    check that it exists. Raises NotFound for an unknown environment."""
    if environment is not None:
        ws.set_suite_environment(pid, sid, suid, environment)
    ws.resolve_environment(pid, sid, ws.get_suite(pid, sid, suid)["environment"])


def start_explore(ws: Workspace, jobs: JobManager, pid: str, sid: str, suid: str,
                  environment: str | None = None) -> dict:
    meta = reconcile(ws, jobs, pid, sid, suid)
    if meta["status"] in BUSY:
        raise RuntimeError("该案例集已有任务在运行")
    _select_environment(ws, pid, sid, suid, environment)
    ws.set_suite_state(pid, sid, suid, status="exploring", message="正在探索站点并生成用例…")
    ws.append_event(pid, sid, suid, "started", "开始探索")
    jobs.submit(_key(pid, sid, suid), lambda: _explore_job(ws, jobs, pid, sid, suid))
    return ws.get_suite(pid, sid, suid)


def cancel_job(ws: Workspace, jobs: JobManager, pid: str, sid: str, suid: str) -> str:
    """Cancel whatever is running on this suite. Exploration stops between pages
    (already-analysed pages are kept); a test run kills its process group, and
    the run is reported as interrupted rather than as a result."""
    meta = reconcile(ws, jobs, pid, sid, suid)
    if meta["status"] == "exploring":
        if not jobs.request_cancel(_key(pid, sid, suid)):
            raise RuntimeError("探索任务已结束")
        ws.append_event(pid, sid, suid, "cancel", "已请求取消，将在当前页面完成后停止")
        return "exploring"
    if meta["status"] == "running":
        run_id = meta.get("current_run")
        if not run_id:
            raise RuntimeError("运行尚未开始，请稍后再试")
        run_dir = ws.suite_project(pid, sid, suid).runs_dir / run_id
        if not run_dir.is_dir():
            # recorded but the runner has not created its directory yet
            raise RuntimeError("运行尚未开始，请稍后再试")
        request_cancel(run_dir)
        ws.append_event(pid, sid, suid, "cancel", f"已请求取消运行 {run_id}")
        return "running"
    raise RuntimeError("当前没有正在进行的任务")


def cancel_explore(ws: Workspace, jobs: JobManager, pid: str, sid: str, suid: str) -> None:
    cancel_job(ws, jobs, pid, sid, suid)


def start_run(ws: Workspace, jobs: JobManager, pid: str, sid: str, suid: str,
              environment: str | None = None) -> dict:
    meta = reconcile(ws, jobs, pid, sid, suid)
    if meta["status"] in BUSY:
        raise RuntimeError("该案例集已有任务在运行")
    _select_environment(ws, pid, sid, suid, environment)
    approved = [s for s in ws.suite_project(pid, sid, suid).load_specs()
                if s.status in ("approved", "active")]
    if not approved:
        raise InvalidInput("没有已通过的用例可运行，请先在“案例”中通过用例")
    ws.set_suite_state(pid, sid, suid, status="running",
                       message=f"正在生成 {len(approved)} 条用例的代码并执行…")
    ws.append_event(pid, sid, suid, "started", f"开始运行 {len(approved)} 条用例")
    jobs.submit(_key(pid, sid, suid), lambda: _run_job(ws, pid, sid, suid))
    return ws.get_suite(pid, sid, suid)


def _explore_job(ws: Workspace, jobs: JobManager, pid: str, sid: str, suid: str) -> None:
    key = _key(pid, sid, suid)
    try:
        proj = ws.suite_project(pid, sid, suid)
        config = proj.load_config()

        def progress(message: str) -> None:
            ws.append_event(pid, sid, suid, "progress", message)

        async def main():
            danger = DangerEngine(config.danger)
            async with ExploreBrowser(config.target, danger,
                                      snapshots_dir=proj.snapshots_dir) as browser:
                model = await run_explore(
                    config, browser,
                    requirements_texts=[r["text"] for r in proj.requirements()],
                    should_stop=lambda: jobs.cancel_requested(key),
                    on_progress=progress)
            proj.save_model(model)
            specs, defects, _notes = await proj.run_plan(config)
            return model, specs, defects

        model, specs, defects = asyncio.run(main())
        # AI proposes expectations for observed assertions; a human accepts them
        gate = proj.gate()
        suggested = suggest_all(gate)
        proj.save_gate_state(gate)
        cancelled = bool(model.stats.get("cancelled"))
        ws.append_event(pid, sid, suid, "done",
                        f"探索{'已取消' if cancelled else '完成'}：{len(model.nodes)} 个页面")
        ws.set_suite_state(
            pid, sid, suid, status="ready",
            message=("探索已取消，" if cancelled else "")
                    + f"探索 {len(model.nodes)} 个页面，生成 {len(specs)} 条用例，"
                    f"待裁决缺陷 {len(defects)} 条，{suggested} 条期望值待确认")
    except Exception as exc:  # noqa: BLE001 — surfaced to the user via suite.message
        _log_failure(ws, pid, sid, suid, "探索失败", exc)


def _run_job(ws: Workspace, pid: str, sid: str, suid: str) -> None:
    try:
        proj = ws.suite_project(pid, sid, suid)
        config = proj.load_config()
        written = asyncio.run(proj.run_codegen(config))
        run_id = f"run_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
        # record the run before it starts, so a cancel request can find its directory
        ws.set_suite_state(pid, sid, suid, status="running",
                           message=f"正在执行 {run_id}", current_run=run_id)
        result = proj.run_execute(config, run_id=run_id)
        if result.interrupted:
            # an interrupted run is incomplete: no triage, no heal proposals from
            # partial evidence, and the message says so
            label = {"cancelled": "已取消", "timeout": "超时终止",
                     "error": "执行异常"}.get(result.interrupted, "已中断")
            detail = f"（{result.error_summary[:200]}）" if result.error_summary else ""
            ws.append_event(pid, sid, suid, "done", f"运行{label}：{run_id}{detail}（结果不完整）")
            ws.set_suite_state(pid, sid, suid, status="ready",
                               message=f"运行{label}（{run_id}），结果不完整，未生成报告与自愈提案{detail}")
            return
        verdicts, _ = proj.run_triage(result)
        proj.build_and_save_report(result, verdicts)
        specs = {s.id: s for s in proj.load_specs()}
        fresh, _skipped = heal.propose(verdicts, proj.load_model(), specs)
        store = heal.store_path(ws.suite_dir(pid, sid, suid))
        heal.save(store, heal.merge(heal.load(store), fresh))
        pending = sum(1 for p in heal.load(store) if p.status == "proposed")
        ws.append_event(pid, sid, suid, "done", f"运行完成：{run_id}")
        ws.set_suite_state(
            pid, sid, suid, status="ready",
            message=f"运行完成：通过 {result.passed} / 失败 {result.failed} / "
                    f"flaky {result.flaky}（生成 {len(written)} 个测试文件，{run_id}）"
                    + (f"；{pending} 条自愈提案待审" if pending else ""))
    except Exception as exc:  # noqa: BLE001
        _log_failure(ws, pid, sid, suid, "运行失败", exc)


def _log_failure(ws: Workspace, pid: str, sid: str, suid: str, label: str,
                 exc: BaseException) -> None:
    detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
    ws.append_event(pid, sid, suid, "error", f"{label}: {detail[:300]}")
    ws.set_suite_state(pid, sid, suid, status="error", message=f"{label}: {detail[:500]}")
    log_dir = ws.suite_dir(pid, sid, suid) / "runs"
    (log_dir / "last_error.txt").write_text(traceback.format_exc(), encoding="utf-8")
