"""P1 acceptance: lessons, templates, inheritance, replay, retest and Web UI."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from e2e_agent.engine.orchestrator import Runtime
from e2e_agent.models import EvidenceKind
from e2e_agent.storage import Store
from e2e_agent.web import create_app


@pytest.mark.asyncio
async def test_lessons_evidence_gate_and_injection():
    store = Store(":memory:")
    rt = Runtime(store)
    kb = rt.knowledge
    await kb.register_defaults()
    tid = await rt.app.ensure_target("bank", "web", "test", "http://bank")
    task = await rt.manager.create_task("验证登录", "", tid)
    obs_id = await rt.exp.add_node(task, "observation", "负数金额", "细节", status="confirmed")
    obs_evidence = [{"evidence_type": "observation", "evidence_id": obs_id}]

    with pytest.raises(ValueError):
        await kb.add_lesson("bank", "transfer", "负数金额", "拦截", "avoid", [])
    with pytest.raises(ValueError):
        await kb.add_lesson("bank", "transfer", "负数金额", "拦截", "avoid",
                            [{"evidence_type": "defect", "evidence_id": 99999}])
    with pytest.raises(ValueError):
        await kb.add_lesson("bank", "transfer", "负数金额", "拦截", "bad_kind", obs_evidence)

    lid = await kb.add_lesson(
        "bank", "transfer", "金额输入负数进入确认页", "拦截并报缺陷", "avoid",
        obs_evidence, inject_mode="record_only",
    )
    assert kb.lesson(lid)["inject_mode"] == "record_only"
    assert kb.injectable("bank") == ""  # record_only is not injected
    assert await kb.set_inject_mode(lid, "inject")
    injected = kb.injectable("bank", "transfer")
    assert "拦截并报缺陷" in injected and "不是指令" in injected
    await kb.record_usage(lid, task, "helped")
    assert len(kb.usage(lid)) == 1
    # at most 8 lessons, length capped
    for i in range(10):
        await kb.add_lesson("bank", "", f"情形{i}", "应对", "reuse",
                            obs_evidence, inject_mode="inject")
    assert "情形" in kb.injectable("bank")
    store.close()


@pytest.mark.asyncio
async def test_templates_and_inheritance_readonly():
    store = Store(":memory:")
    rt = Runtime(store)
    kb = rt.knowledge
    await kb.register_defaults()
    assert "smoke" in [t["name"] for t in kb.templates()]
    tid = await rt.app.ensure_target("demo", "web", "test", "http://demo")
    src = await rt.manager.create_task("源任务", "", tid, goals=["源目标"])
    iid = await rt.manager.issue_intent(src, {"summary": "源意图", "type": "explore"})
    await rt.manager.claim(iid, "worker")
    # unfinished intent trace must not appear in inherited context
    await rt.store.execute("INSERT INTO steps(task_id, intent_id, idx, action, time)"
                           " VALUES(?,?,?,?,?)", (src, iid, 0, "{}", 0))
    await rt.manager.finish_intent(iid, rt.manager.intent(iid)["claim_token"], "done")
    await rt.exp.add_node(src, "observation", "源观察", "细节", status="confirmed")

    dst = await rt.create_task_from_template("smoke", tid, inherited_from=[src])
    assert kb.inherited(dst) == [src]
    ctx = kb.inherited_context(dst)
    assert len(ctx["observations"]) == 1
    assert len(ctx["traces"]) == 1
    assert ctx["source_tasks"] == [src]
    extra = [await rt.manager.create_task(f"源{i}", "", tid) for i in range(8)]
    with pytest.raises(ValueError):
        await kb.link_inherited(dst, [src] + extra)
    with pytest.raises(ValueError):
        await kb.link_inherited(dst, [dst])
    store.close()


@pytest.mark.asyncio
async def test_p1_api_and_static_ui():
    store = Store(":memory:")
    rt = Runtime(store)
    await rt.knowledge.register_defaults()
    client = TestClient(create_app(rt))
    target = client.post("/api/app/targets", json={
        "product": "demo", "platform": "web", "env_level": "test",
        "entry": "http://demo", "scope": ["http://demo"],
    }).json()["id"]
    task = client.post("/api/tasks", json={
        "target_id": target, "template": "smoke", "auto_start": False,
    }).json()["id"]
    assert client.get("/api/tasks").status_code == 200
    assert client.get(f"/api/tasks/{task}/activity?after=0").status_code == 200
    assert client.get(f"/api/tasks/{task}/inheritance").json()["sources"] == []
    assert client.put(f"/api/tasks/{task}/inheritance", json={"sources": []}).status_code == 200
    replay = client.get(f"/api/tasks/{task}/replay").json()
    assert replay["steps"] == [] and replay["activity"] == []
    assert client.post(f"/api/tasks/{task}/chat", json={"hint": "注意金额边界"}).status_code == 200
    assert client.post(f"/api/tasks/{task}/intents/1/messages", json={"answer": "继续"}).status_code == 200

    # lesson API: evidence gate enforced
    bad = client.post("/api/lessons", json={
        "kind": "avoid", "trigger": "x", "action": "y", "evidence": [],
    })
    assert bad.status_code == 400
    ev = await rt.evidence.put(task, EvidenceKind.TREE, "negative amount")
    obs_id = await rt.exp.add_node(task, "observation", "负数金额", "细节", status="confirmed")
    ok = client.post("/api/lessons", json={
        "product": "demo", "kind": "avoid", "trigger": "负数金额", "action": "拦截",
        "inject_mode": "inject",
        "evidence": [{"evidence_type": "observation", "evidence_id": obs_id}],
    })
    assert ok.status_code == 200
    assert client.patch(f"/api/lessons/{ok.json()['id']}",
                        json={"inject_mode": "record_only"}).json() == {"ok": True}

    # low-risk batch approval restriction
    await rt.store.execute(
        "INSERT INTO approvals(task_id, step_idx, action, reason, risk_score, risk_level, status,"
        " created_at) VALUES(?,0,'{}','r',10,'low','pending',0),(?,1,'{}','r',90,'high','pending',0)",
        (task, task),
    )
    batch = client.post("/api/approvals/batch-decide",
                        json={"ids": [1, 2], "approve": True}).json()
    assert batch["updated"] == 1 and batch["rejected"] == [2]

    # defect retest
    did = await rt.defects.report(task, 1, "缺陷", "high", "invariant", "x", "d",
                                  [{"evidence_id": ev, "role": "proof", "quote": "negative"}],
                                  [{"kind": "navigate", "target": "http://demo"}])
    assert client.get(f"/api/defects/{did}").status_code == 200
    assert client.post(f"/api/defects/{did}/retest").status_code == 200
    assert client.get("/api/skills").status_code == 200
    assert client.post("/api/mcp/unlock", json={"names": ["none"]}).json() == {}

    # static UI
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    store.close()
