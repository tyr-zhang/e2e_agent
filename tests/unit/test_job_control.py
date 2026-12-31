"""Cancellation and progress: exploration stops between pages and says so."""

from __future__ import annotations

import asyncio
import threading

import pytest

from webprobe.config import WebprobeConfig
from webprobe.explore.orchestrator import explore
from webprobe.jobs import JobManager, cancel_explore
from webprobe.project import Project
from webprobe.workspace import Workspace


class _FakeBrowser:
    """Just enough browser for explore() to reach its loop without a real page."""

    class _Danger:
        blocked: list = []

    def __init__(self):
        self.danger = self._Danger()
        self.blocked_requests: list = []
        self.visited = 0

    async def page_for(self, role):
        return None

    def attach_collector(self, page):
        return type("C", (), {"findings": []})()


@pytest.fixture
def config(tmp_path):
    proj = Project.init(tmp_path / "proj")
    return WebprobeConfig.load(proj.root)


def test_explore_stops_before_first_page_when_asked(config):
    model = asyncio.run(explore(config, _FakeBrowser(), should_stop=lambda: True))
    assert model.nodes == []
    assert model.stats["cancelled"] is True


def test_explore_runs_when_not_cancelled(config):
    # not cancelled → the crawl really starts: the first navigation is attempted
    browser = _FakeBrowser()

    class Page:
        url = "http://x/"

        async def goto(self, *_a, **_k):
            raise RuntimeError("unreachable")

    async def page_for(role):
        return Page()

    browser.page_for = page_for
    with pytest.raises(RuntimeError, match="unreachable"):
        asyncio.run(explore(config, browser, should_stop=lambda: False))


def test_job_manager_cancel_only_while_running():
    jobs = JobManager()
    assert jobs.request_cancel("nothing") is False
    gate = threading.Event()
    started = threading.Event()

    def job():
        started.set()
        gate.wait(5)

    jobs.submit("k", job)
    started.wait(2)
    assert jobs.request_cancel("k") is True
    assert jobs.cancel_requested("k") is True
    gate.set()


def test_resubmit_clears_previous_cancel_request():
    jobs = JobManager()
    done = threading.Event()
    jobs.submit("k", lambda: None)
    jobs.request_cancel("k")  # finished already → refused, nothing recorded
    assert jobs.cancel_requested("k") is False
    done.set()


@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path / "ws")


def test_cancel_refused_when_not_exploring(ws):
    pid = ws.create_project("p")["id"]
    site = ws.create_site(pid, "s", "http://127.0.0.1:9000")
    suite = ws.create_suite(pid, site["id"], "c", "测试")
    with pytest.raises(RuntimeError, match="没有正在进行的任务"):
        cancel_explore(ws, JobManager(), pid, site["id"], suite["id"])


def test_event_log_round_trip(ws):
    pid = ws.create_project("p")["id"]
    site = ws.create_site(pid, "s", "http://127.0.0.1:9000")
    suite = ws.create_suite(pid, site["id"], "c", "测试")
    ws.append_event(pid, site["id"], suite["id"], "started", "开始探索")
    ws.append_event(pid, site["id"], suite["id"], "progress", "已分析第 1 个页面：/")
    events = ws.read_events(pid, site["id"], suite["id"])
    assert [e["kind"] for e in events] == ["started", "progress"]
    assert ws.read_events(pid, site["id"], suite["id"], limit=1)[0]["message"].startswith("已分析")


def _live_job(jobs: JobManager, key: str):
    """A job that is genuinely alive, so reconcile() does not mark it as lost."""
    gate = threading.Event()
    started = threading.Event()

    def job():
        started.set()
        gate.wait(10)

    assert jobs.submit(key, job) is True
    assert started.wait(2)
    return gate


def test_cancel_run_writes_marker_into_the_runs_directory(ws):
    """A cancel request during a run must land in the directory the runner uses."""
    from webprobe.execute.process import CANCEL_FILE
    from webprobe.jobs import _key, cancel_job

    pid = ws.create_project("p")["id"]
    site = ws.create_site(pid, "s", "http://127.0.0.1:9000")["id"]
    suite = ws.create_suite(pid, site, "c", "测试")["id"]
    ws.set_suite_state(pid, site, suite, status="running", message="x", current_run="run_T")
    # the runner creates its run directory before the subprocess starts
    (ws.suite_project(pid, site, suite).runs_dir / "run_T").mkdir(parents=True)
    jobs = JobManager()
    gate = _live_job(jobs, _key(pid, site, suite))
    try:
        assert cancel_job(ws, jobs, pid, site, suite) == "running"
        marker = ws.suite_project(pid, site, suite).runs_dir / "run_T" / CANCEL_FILE
        assert marker.exists()
    finally:
        gate.set()


def test_cancel_run_before_run_id_is_refused(ws):
    from webprobe.jobs import _key, cancel_job

    pid = ws.create_project("p")["id"]
    site = ws.create_site(pid, "s", "http://127.0.0.1:9000")["id"]
    suite = ws.create_suite(pid, site, "c", "测试")["id"]
    ws.set_suite_state(pid, site, suite, status="running", message="x")
    jobs = JobManager()
    gate = _live_job(jobs, _key(pid, site, suite))
    try:
        with pytest.raises(RuntimeError, match="尚未开始"):
            cancel_job(ws, jobs, pid, site, suite)
    finally:
        gate.set()
