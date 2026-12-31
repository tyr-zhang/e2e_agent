"""P1 end-to-end acceptance (design §17 P1 exit criteria).

Exit condition: 测试人员不使用命令行即可完成：
创建任务、处理审批、复核缺陷、查看覆盖。

The operator drives the real Web UI (FastAPI + static JS + SSE) against the real
demo_target. A file-backed SQLite store is shared between the Web server and the
engine so exploration/approval/defect artifacts are produced by the same runtime
that the UI renders, and verified through browser interactions.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from typing import Any

import pytest
import uvicorn
from playwright.async_api import Page, async_playwright

from demo_target.app import create_app as create_demo_app
from e2e_agent.engine.orchestrator import Runtime
from e2e_agent.models import Action, DangerLevel, GateDecision
from e2e_agent.storage import Store
from e2e_agent.web import create_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    demo_port, ui_port = _free_port(), _free_port()
    db_path = str(tmp_path_factory.mktemp("p1_acceptance") / "e2e.db")
    evidence_dir = str(tmp_path_factory.mktemp("p1_evidence"))

    demo_app = create_demo_app({"console-error", "http-5xx", "negative-total"})
    demo_srv = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=demo_port,
                                             log_level="error"))
    ui_srv = uvicorn.Server(uvicorn.Config(
        create_app(Runtime(Store(db_path), evidence_dir=evidence_dir)),
        host="127.0.0.1", port=ui_port, log_level="error",
    ))
    threads = [threading.Thread(target=s.run, daemon=True) for s in (demo_srv, ui_srv)]
    for t in threads:
        t.start()
    for port in (demo_port, ui_port):
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError(f"server on {port} did not start")
    yield {"demo": f"http://127.0.0.1:{demo_port}", "ui": f"http://127.0.0.1:{ui_port}",
           "db": db_path, "evidence_dir": evidence_dir}
    for s in (ui_srv, demo_srv):
        s.should_exit = True
    for t in threads:
        t.join(timeout=5)


async def _api(page: Page, method: str, path: str, body: Any = None) -> Any:
    """Call the same HTTP API the UI uses, from the browser session."""
    return await page.evaluate(
        """async ([method, path, body]) => {
            const r = await fetch(path, {
                method,
                headers: {'Content-Type': 'application/json'},
                body: body !== null ? JSON.stringify(body) : undefined,
            });
            const data = await r.json();
            if (!r.ok) throw new Error(JSON.stringify(data));
            return data;
        }""",
        [method, path, body],
    )


@pytest.mark.asyncio
async def test_operator_journey_without_cli(env):
    """Operator creates a task, handles approvals, reviews defects and coverage via UI."""
    ui, demo = env["ui"], env["demo"]
    store = Store(env["db"])
    rt = Runtime(store, evidence_dir=env["evidence_dir"])
    await rt.knowledge.register_defaults()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))

        # 0. Register the target through the Web API (no CLI)
        await page.goto(ui + "/#/tasks")
        await page.wait_for_selector("#nt-target")
        target = await _api(page, "POST", "/api/app/targets", {
            "product": "acceptance", "platform": "web", "env_level": "test",
            "entry": demo, "scope": [demo],
            "roles": {"customer": {"username": "customer", "password": "customer123"}},
        })
        await page.reload()
        await page.wait_for_selector("#nt-target option", state="attached")
        assert "acceptance" in await page.locator("#nt-target").inner_text()

        # 1. Create a task entirely via the UI form (template + goal)
        await page.select_option("#nt-template", "smoke")
        await page.fill("#nt-goal", "验收：验证首页与订单页可用")
        await page.get_by_role("button", name="创建并开始").click()
        await page.wait_for_function("() => /^#\\/tasks\\/\\d+$/.test(location.hash)")
        await page.wait_for_selector("h1")
        task_id = int(page.url.split("/")[-1])
        assert task_id >= 1
        detail = await _api(page, "GET", f"/api/tasks/{task_id}")
        assert detail["task"]["goal"] == "验收：验证首页与订单页可用"

        # 2. The UI-started engine runs real exploration against demo_target;
        # wait for it to finish (poll the same API the UI uses).
        for _ in range(120):
            report = await _api(page, "GET", f"/api/tasks/{task_id}")
            done = report["task"]["status"] in ("completed", "terminated", "paused")
            started = bool(report["intents"])
            if started and done or (len(report["observations"]) >= 1 and not any(
                    s in ("open", "running") for s in report["intents"])):
                break
            await asyncio.sleep(0.25)
        assert report["usage"]["tokens"] == 0  # offline mode
        assert len(report["observations"]) >= 1
        cov = report["coverage"]
        assert cov["known_screens"] >= 1
        assert cov["reach"] > 0
        assert cov["verified"] > 0
        assert cov["assertion_density"] > 0

        # 3. View coverage on the task detail page (UI renders live numbers via SSE)
        await page.reload()
        await page.wait_for_selector("h1")
        await page.wait_for_function(
            "() => document.getElementById('view').innerText.includes('100%')"
        )
        body = await page.locator("#view").inner_text()
        assert "到达覆盖率" in body and "验证覆盖率" in body and "覆盖缺口" in body
        assert "100%" in body  # verified coverage is rendered, not blank

        # 4. SSE stream delivers activity with resume-from-breakpoint
        first_activity = await _api(page, "GET", f"/api/tasks/{task_id}/activity?after=0")
        assert len(first_activity) >= 2
        await _api(page, "POST", f"/api/tasks/{task_id}/hints", {"text": "验收线索"})
        resumed = await _api(page, "GET",
                             f"/api/tasks/{task_id}/activity?after={first_activity[-1]['id']}")
        assert any(a["kind"] == "hint" for a in resumed)

        # 5. Create a real pending approval through the guard and process it in the UI
        created = await _api(page, "POST", f"/api/tasks/{task_id}/intents", {
            "summary": "验收审批意图", "type": "explore",
            "dimension": "smoke", "platform": "web", "anchors": {},
        })
        iid = int(created["id"])
        token = await rt.manager.claim(iid, "worker-approval")
        assert token
        guard = rt.guard_for(task_id)
        await guard.register_exemption(None, 1, "测试环境沙箱已隔离")
        dec, rule, aid = await guard.decide(
            Action("tap", "e0", value=""), DangerLevel.RED, "保存设置",
            "S1", demo + "/", iid, 99,
        )
        assert dec == GateDecision.ESCALATE and aid
        await rt.manager.finish_intent(iid, token, "done")
        await page.goto(ui + "/#/approvals")
        await page.wait_for_function(
            "() => document.getElementById('view').innerText.includes('审批收件箱')"
        )
        approvals_text = await page.locator("#view").inner_text()
        assert "豁免的红色动作需每次审批" in approvals_text
        await page.locator("#view tbody button.sm.primary").first.click()
        await page.wait_for_function(
            "() => !document.getElementById('view').innerText.includes('豁免的红色动作需每次审批')"
        )
        assert (await _api(page, "GET", f"/api/approvals?task_id={task_id}")) == []

        # 6. Report a defect with real evidence, review and retest in the UI
        tree_ev = await rt.evidence.put(task_id, "tree", "console.error: undefined")
        did = await rt.defects.report(
            task_id, iid, "控制台出现 undefined", "high", "invariant", "console_errors",
            "演示站点预埋的控制台错误",
            [{"evidence_id": tree_ev, "role": "proof", "quote": "console.error"}],
            [{"kind": "navigate", "target": demo + "/analytics"}],
        )
        await page.goto(ui + "/#/defects")
        await page.wait_for_function(
            "() => document.getElementById('view').innerText.includes('控制台出现 undefined')"
        )
        defects_text = await page.locator("#view").inner_text()
        assert "L2" in defects_text
        await page.locator("#view tbody button", has_text="复测").first.click()
        await page.wait_for_timeout(400)
        d = await _api(page, "GET", f"/api/defects/{did}")
        assert d["verification_status"] in ("unverified", "verified")
        assert d["evidence_level"] in ("L2", "L3")

        # 7. Dual-trajectory replay shows aligned decision + device steps
        await page.goto(ui + f"/#/replay/{task_id}")
        await page.wait_for_function(
            "() => document.getElementById('view').innerText.includes('双轨迹回放')"
        )
        replay_text = await page.locator("#view").inner_text()
        assert "双轨迹回放" in replay_text and "决策轨迹" in replay_text
        assert "设备轨迹" in replay_text and "observe" in replay_text
        replay = await _api(page, "GET", f"/api/tasks/{task_id}/replay")
        assert len(replay["steps"]) >= 1
        assert replay["steps"][0]["before_screen"] or replay["steps"][0]["after_screen"]

        # 8. Lessons: create with evidence gate and toggle inject mode through UI
        obs_id = report["observations"][0]["id"]
        await page.goto(ui + "/#/lessons")
        await page.wait_for_selector("#ls-trigger")
        await page.fill("#ls-trigger", "演示站点控制台错误")
        await page.fill("#ls-action", "记录不变量命中并报缺陷")
        await page.fill("#ls-evidence",
                        json.dumps([{"evidence_type": "observation", "evidence_id": obs_id}]))
        await page.get_by_role("button", name="保存经验").click()
        await page.wait_for_timeout(300)
        lessons = await _api(page, "GET", "/api/lessons?product=acceptance")
        assert len(lessons) == 1 and lessons[0]["inject_mode"] == "record_only"
        assert lessons[0]["trigger"] in await page.locator("#view").inner_text()
        # Switch to inject mode via the UI dropdown
        await page.locator("#view select").last.select_option("inject")
        await page.wait_for_timeout(200)
        assert "拦截并报缺陷" in rt.knowledge.injectable("acceptance") or \
            "记录不变量命中并报缺陷" in rt.knowledge.injectable("acceptance")

        # 9. Templates & inheritance: create child task from template via API, view in UI
        child = await _api(page, "POST", "/api/tasks", {
            "target_id": target["id"], "template": "full_explore",
            "goal": "验收：继承经验的子任务", "auto_start": False,
            "inherited_from": [task_id],
        })
        inheritance = await _api(page, "GET", f"/api/tasks/{child['id']}/inheritance")
        assert inheritance["sources"] == [task_id]
        assert len(inheritance["context"]["observations"]) >= 1
        await page.goto(ui + "/#/templates")
        await page.wait_for_function(
            "() => document.getElementById('view').innerText.includes('模板与知识')"
        )
        assert "full_explore" in await page.locator("#view").inner_text()

        # 10. Task list reflects created tasks and token usage
        await page.goto(ui + "/#/tasks")
        await page.wait_for_function(
            "() => document.getElementById('view').innerText.includes('任务列表')"
        )
        tasks_text = await page.locator("#view").inner_text()
        assert "验收：验证首页与订单页可用" in tasks_text
        assert "验收：继承经验的子任务" in tasks_text
        assert "0 /" in tasks_text

        assert not errors, errors
        await browser.close()
    store.close()
