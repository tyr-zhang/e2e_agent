"""Management API over the workspace hierarchy. Seeds cases directly (no browser,
no LLM); exploration itself is covered by the e2e pipeline test."""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from webprobe.jobs import JobManager
from webprobe.schemas import DefectCandidate, TestSpec
from webprobe.web import create_app
from webprobe.workspace import Workspace


def _observed_spec(spec_id: str) -> TestSpec:
    return TestSpec(
        id=spec_id, title=f"观察 {spec_id}", requirements=[], steps=[],
        assertions=[{"kind": "url_is", "target": "url", "source": "observed",
                     "observed": "/home", "question": "首页跳转到哪里？"}],
    )


def _r_spec(spec_id: str) -> TestSpec:
    return TestSpec(
        id=spec_id, title=f"需求 {spec_id}", requirements=["R-001"], steps=[],
        assertions=[{"kind": "url_is", "target": "url", "source": "R-001",
                     "expect": "/", "quote": "用户进入首页应停留在根路径"}],
    )


@pytest.fixture
def env(tmp_path):
    ws_root = tmp_path / "ws"
    client = TestClient(create_app(ws_root))
    p = client.post("/api/projects", json={"name": "电商"}).json()
    s = client.post(f"/api/projects/{p['id']}/sites", json={
        "name": "商城", "base_url": "https://shop.example.com",
    }).json()
    c = client.post(f"/api/projects/{p['id']}/sites/{s['id']}/suites", json={
        "name": "下单", "instructions": "用户可以进入首页\n需要观察首页跳转",
    }).json()
    base = f"/api/projects/{p['id']}/sites/{s['id']}/suites/{c['id']}"
    proj = Workspace(ws_root).suite_project(p["id"], s["id"], c["id"])
    return client, base, proj


def test_create_flow_and_suite_detail(env):
    client, base, _ = env
    detail = client.get(base).json()
    assert detail["status"] == "idle"
    assert detail["site"]["base_url"] == "https://shop.example.com"
    assert detail["model"] is None
    assert detail["coverage"]["total"] == 2  # two instruction lines → two requirements


def test_bad_input_is_400_and_unknown_is_404(env):
    client, base, _ = env
    assert client.post("/api/projects", json={"name": "  "}).status_code == 400
    assert client.get("/api/projects/p-nope0000").status_code == 404
    assert client.get(f"{base}/cases/..%2Fx").status_code in (400, 404)
    assert client.get(f"{base}/cases/CASE-404").status_code == 404


def test_approve_blocked_until_observed_filled_then_persists(env):
    client, base, proj = env
    proj.save_spec(_observed_spec("CASE-001"))
    res = client.post(f"{base}/cases/CASE-001/approve", json={"by": "t"})
    assert res.status_code == 409
    assert "未填写期望值" in res.json()["detail"]

    aid = client.get(f"{base}/cases/CASE-001").json()["assertions"][0]["assertion_id"]
    fill = client.post(f"{base}/cases/CASE-001/assertions/{aid}/fill",
                       json={"expect": "/home", "by": "t"})
    assert fill.status_code == 200, fill.text
    # the human-filled expectation must survive a reload from disk
    assert proj.load_specs()[0].assertions[0].filled_by == "t"

    ok = client.post(f"{base}/cases/CASE-001/approve", json={"by": "t"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "approved"


def test_defect_queue_blocks_approval(env):
    client, base, proj = env
    proj.save_spec(_r_spec("CASE-003"))
    gate = proj.gate()
    defect = gate.add_defect(DefectCandidate(id="DEF-0001", title="控制台报错",
                                             source="invariant", detail="", evidence=""))
    proj.save_gate_state(gate)
    blocked = client.post(f"{base}/cases/CASE-003/approve", json={"by": "t"})
    assert blocked.status_code == 409
    assert "缺陷队列未清空" in blocked.json()["detail"]

    client.post(f"{base}/defects/{defect.id}/resolve",
                json={"action": "false-positive", "reason": "误报", "by": "t"})
    assert client.post(f"{base}/cases/CASE-003/approve", json={"by": "t"}).status_code == 200


def test_patch_and_delete_case(env):
    client, base, proj = env
    proj.save_spec(_r_spec("CASE-010"))
    patched = client.patch(f"{base}/cases/CASE-010", json={"title": "新标题", "priority": "P0"})
    assert patched.status_code == 200
    assert patched.json()["title"] == "新标题"
    assert client.patch(f"{base}/cases/CASE-010", json={"risk": "purple"}).status_code == 400
    assert client.delete(f"{base}/cases/CASE-010").status_code == 204
    assert client.get(f"{base}/cases/CASE-010").status_code == 404


def test_run_without_approved_cases_is_rejected(env):
    client, base, proj = env
    proj.save_spec(_r_spec("CASE-020"))
    res = client.post(f"{base}/run")
    assert res.status_code == 400
    assert "没有已通过的用例" in res.json()["detail"]


def test_stale_busy_status_is_reconciled(env):
    client, base, _ = env
    from webprobe.jobs import reconcile

    parts = base.strip("/").split("/")  # api / projects / pid / sites / sid / suites / suid
    pid, sid, suid = parts[2], parts[4], parts[6]
    ws = client.app.state.workspace
    # simulate a server restart mid-job: status says exploring, no live thread
    ws.set_suite_state(pid, sid, suid, status="exploring", message="…")
    meta = reconcile(ws, JobManager(), pid, sid, suid)
    assert meta["status"] == "error"
    assert "中断" in meta["message"]


def test_job_manager_is_exclusive_per_key():
    jobs = JobManager()
    gate = threading.Event()
    started = threading.Event()

    def long_job():
        started.set()
        gate.wait(5)

    assert jobs.submit("suite-a", long_job) is True
    started.wait(2)
    assert jobs.is_running("suite-a")
    assert jobs.submit("suite-a", lambda: None) is False  # same suite: refused
    assert jobs.submit("suite-b", lambda: None) is True   # other suite: fine
    gate.set()


def test_failed_explore_marks_suite_error_not_ready(tmp_path, monkeypatch):
    """A job that raises must end in `error` with the message, never `ready`
    (regression: a login-blocked explore used to look like a success)."""
    from webprobe import jobs as jobs_mod

    ws = Workspace(tmp_path / "ws")
    p = ws.create_project("p")
    s = ws.create_site(p["id"], "s", "https://a.example.com")
    c = ws.create_suite(p["id"], s["id"], "c", "测试")

    def fail_inside_loop(coro):
        coro.close()  # consume the coroutine so no "never awaited" warning
        raise RuntimeError("探索被登录页拦截（3 次重定向到 /login）")

    monkeypatch.setattr(jobs_mod.asyncio, "run", fail_inside_loop)
    jobs_mod._explore_job(ws, jobs_mod.JobManager(), p["id"], s["id"], c["id"])
    meta = ws.get_suite(p["id"], s["id"], c["id"])
    assert meta["status"] == "error"
    assert "登录页" in meta["message"]
    assert ws.read_events(p["id"], s["id"], c["id"])[-1]["kind"] == "error"
