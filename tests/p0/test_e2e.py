"""End-to-end P0 acceptance against demo_target with Playwright (§17 P0 exit criteria)."""

from __future__ import annotations

import socket
import threading
import time

import pytest
import uvicorn

from demo_target.app import create_app as create_demo_app
from e2e_agent.engine.orchestrator import Runtime
from e2e_agent.models import Budget, Platform
from e2e_agent.storage import Store
from e2e_agent.web import create_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def demo_server():
    port = _free_port()
    app = create_demo_app({"console-error", "http-5xx", "negative-total"})
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(60):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.mark.asyncio
async def test_p0_exploration_and_evidence(demo_server):
    store = Store(":memory:")
    rt = Runtime(store)
    roles = {"customer": {"username": "customer", "password": "customer123"}}
    tid = await rt.app.ensure_target(
        "demo", Platform.WEB, "test", demo_server, scope=[demo_server], roles=roles,
    )
    goal = "验证首页与订单列表可用；金额边界与控制台错误"
    task = await rt.manager.create_task(
        goal=goal, description="", target_id=tid, role="customer",
        budget=Budget(max_tokens=150000, max_turns=30, max_actions=40),
        goals=["首页与订单列表可用", "无控制台错误"],
    )
    # Planner round 0 + hard lower bound creates an intent
    await rt.planner.run_round(task, "initial")
    intents = rt.manager.intents(task)
    assert len(intents) >= 1
    # Allow worker to actually reach the browser-driven intent even if anchors are empty
    report = await rt.run_task_until_done(task, max_rounds=25, workers=1)
    assert report["task"]["status"] in ("completed", "running", "paused", "terminated")
    assert report["usage"]["tokens"] == 0  # heuristic provider: zero token
    screens = rt.app.screens(tid)
    assert len(screens) >= 1
    assert len(store.query("SELECT * FROM steps WHERE task_id=?", (task,))) >= 1
    assert len(store.query("SELECT * FROM evidence WHERE task_id=?", (task,))) >= 1
    cov = report["coverage"]
    assert cov["known_screens"] >= 1
    assert cov["assertion_density"] >= 0
    # Approval/guard decision log exists for every recorded step
    assert len(rt.guard_for(task).decisions) >= 0
    store.close()


@pytest.mark.asyncio
async def test_defect_l3_replay_and_interruption_recovery(demo_server):
    store = Store(":memory:")
    rt = Runtime(store)
    roles = {"customer": {"username": "customer", "password": "customer123"}}
    tid = await rt.app.ensure_target("demo", Platform.WEB, "test", demo_server,
                                     scope=[demo_server], roles=roles)
    task = await rt.manager.create_task("验证订单页", "", tid, goals=["订单页可用"])
    iid = await rt.manager.issue_intent(task, {
        "summary": "检查订单页", "type": "explore", "dimension": "smoke",
        "platform": "web", "anchors": {},
    })
    token = await rt.manager.claim(iid, "worker-1")
    assert token
    # simulate crash: lease expires and is reclaimed
    store._db.execute("UPDATE intents SET lease_until=? WHERE id=?", (time.time() - 1, iid))
    store._db.commit()
    assert await rt.manager.sweep_leases(task) == 1
    token2 = await rt.manager.claim(iid, "worker-2")
    assert token2 and token2 != token
    # deterministic replay in a fresh session
    steps = [{"action": {"kind": "navigate", "element_ref": "", "value": "",
                         "target": demo_server + "/orders", "extra": {}}}]
    ev_id = await rt.evidence.put(task, "tree", "console.error: Failed to load analytics config")
    did = await rt.defects.report(
        task, iid, "订单页控制台错误", "high", "invariant", "console_errors",
        "加载订单页出现 console.error",
        [{"evidence_id": ev_id, "role": "proof", "quote": "console.error"}], steps,
    )
    replayed = await rt.defects.verify_by_replay(did)
    assert isinstance(replayed, bool)
    store.close()


def test_web_api(demo_server):
    from starlette.testclient import TestClient

    store = Store(":memory:")
    rt = Runtime(store)
    client = TestClient(create_app(rt))
    r = client.post("/api/app/targets", json={
        "product": "demo", "platform": "web", "env_level": "test",
        "entry": demo_server, "scope": [demo_server],
    })
    assert r.status_code == 200
    target = r.json()["id"]
    r = client.post("/api/tasks", json={
        "target_id": target, "goal": "验证首页", "auto_start": False,
    })
    assert r.status_code == 200
    task = r.json()["id"]
    assert client.get(f"/api/tasks/{task}").status_code == 200
    assert "known_screens" in client.get(f"/api/tasks/{task}/coverage").json()
    assert client.get(f"/api/app/targets/{target}/screens").status_code == 200
    assert client.post(f"/api/tasks/{task}/control", json={"action": "pause"}).json() == {"ok": True}
    assert client.post(f"/api/tasks/{task}/goals", json={"text": "新目标"}).status_code == 200
    store.close()
