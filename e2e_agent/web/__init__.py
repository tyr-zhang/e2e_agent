"""FastAPI + SSE + static UI (design §11, §15) and P1 knowledge endpoints."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from ..engine.orchestrator import Runtime
from ..models import Budget
from ..storage import Store

STATIC_DIR = Path(__file__).parent / "static"


def create_app(runtime: Runtime | None = None) -> FastAPI:
    rt = runtime or Runtime(Store(":memory:"))
    app = FastAPI(title="E2E Agent")
    app.state.runtime = rt

    # ---- tasks ---------------------------------------------------------

    @app.post("/api/app/targets")
    async def create_target(payload: dict[str, Any]):
        tid = await rt.app.ensure_target(
            payload["product"], payload.get("platform", "web"),
            payload.get("env_level", "test"), payload["entry"],
            scope=payload.get("scope"), roles=payload.get("roles"),
            config=payload.get("config"),
        )
        return {"id": tid}

    @app.get("/api/app/targets")
    async def list_targets():
        rows = rt.store.query(
            "SELECT t.*, p.name AS product FROM targets t"
            " JOIN products p ON p.id=t.product_id ORDER BY t.id"
        )
        for r in rows:
            r["scope"] = rt.store._u(r["scope"], [])
            r["roles"] = rt.store._u(r["roles"], {})
            r["config"] = rt.store._u(r["config"], {})
        return rows

    @app.post("/api/tasks")
    async def create_task(payload: dict[str, Any]):
        target_id = int(payload["target_id"])
        try:
            rt.app.get_target(target_id)
        except KeyError:
            raise HTTPException(404, "target not found") from None
        b = payload.get("budget") or {}
        template = payload.get("template")
        if template:
            try:
                tid = await rt.create_task_from_template(
                    template, target_id, role=payload.get("role", "customer"),
                    goal=payload.get("goal"), inherited_from=payload.get("inherited_from"),
                )
            except KeyError as exc:
                raise HTTPException(400, str(exc)) from None
        else:
            tid = await rt.manager.create_task(
                payload["goal"], payload.get("description", ""), target_id,
                role=payload.get("role", "customer"),
                constraints=payload.get("constraints", []),
                budget=Budget(**b), goals=payload.get("goals"),
            )
            if payload.get("inherited_from"):
                try:
                    await rt.knowledge.link_inherited(tid, payload["inherited_from"])
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from None
        if payload.get("auto_start", True):
            await rt.start_task(tid, workers=int(payload.get("workers", 1)))
        return {"id": tid}

    @app.get("/api/tasks")
    async def list_tasks():
        rows = rt.store.query("SELECT * FROM tasks ORDER BY id DESC")
        for r in rows:
            r["budget"] = rt.store._u(r["budget"], {})
            r["constraints"] = rt.store._u(r["constraints"], [])
            r["coverage"] = rt.coverage.summary(int(r["id"]), int(r["target_id"]))
            r["tokens"] = rt.pool.tokens_used(int(r["id"]))
        return rows

    @app.post("/api/tasks/{task_id}/control")
    async def control_task(task_id: int, payload: dict[str, Any]):
        action = payload.get("action", "")
        if action == "terminate":
            await rt.stop_task(task_id)
        ok = await rt.manager.control(task_id, action)
        if not ok:
            raise HTTPException(400, "invalid control")
        return {"ok": True}

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: int):
        return rt.report(task_id)

    @app.get("/api/tasks/{task_id}/activity/stream")
    async def stream(task_id: int, after: int = 0):
        """SSE activity stream with resume from a breakpoint (§15)."""
        async def gen():
            last = max(0, after)
            while True:
                rows = rt.store.query(
                    "SELECT * FROM activity WHERE task_id=? AND id>? ORDER BY id", (task_id, last)
                )
                for r in rows:
                    last = int(r["id"])
                    yield f"id: {last}\ndata: {json.dumps(r, ensure_ascii=False)}\n\n"
                await asyncio.sleep(0.3)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/api/tasks/{task_id}/activity")
    async def activity(task_id: int, after: int = 0):
        return rt.store.query(
            "SELECT * FROM activity WHERE task_id=? AND id>? ORDER BY id", (task_id, after)
        )

    @app.post("/api/tasks/{task_id}/goals")
    async def add_goal(task_id: int, payload: dict[str, Any]):
        gid = await rt.exp.add_goal(task_id, payload["text"])
        await rt.notify_change(task_id)
        return {"id": gid}

    @app.post("/api/tasks/{task_id}/hints")
    async def add_hint(task_id: int, payload: dict[str, Any]):
        nid = await rt.exp.add_node(
            task_id, "hint", payload["text"], status="active",
            meta={"author": payload.get("author", "human")},
        )
        await rt.store.activity(task_id, "hint", {"id": nid, "text": payload["text"]})
        await rt.notify_change(task_id)
        return {"id": nid}

    @app.post("/api/tasks/{task_id}/intents")
    async def add_intent(task_id: int, payload: dict[str, Any]):
        iid = await rt.manager.issue_intent(task_id, payload, source="human")
        await rt.notify_change(task_id)
        return {"id": iid}

    @app.post("/api/tasks/{task_id}/intents/{iid}/control")
    async def control_intent(task_id: int, iid: int, payload: dict[str, Any]):
        ok = await rt.manager.control_intent(iid, payload["action"],
                                             payload.get("reason", ""), task_id)
        await rt.notify_change(task_id)
        return {"ok": ok}

    @app.post("/api/tasks/{task_id}/intents/{iid}/messages")
    async def answer_operator(task_id: int, iid: int, payload: dict[str, Any]):
        """Resume a paused intent after the operator's answer (§11)."""
        await rt.store.execute(
            "INSERT INTO activity(task_id, kind, payload, time) VALUES(?,?,?,?)",
            (task_id, "operator_answer",
             rt.store._j({"intent_id": iid, "answer": payload.get("answer", "")}),
             time.time()),
        )
        ok = await rt.manager.control_intent(iid, "resume", task_id=task_id)
        await rt.notify_change(task_id)
        return {"ok": ok}

    @app.get("/api/tasks/{task_id}/coverage")
    async def get_coverage(task_id: int):
        t = rt.manager.task(task_id)
        return rt.coverage.summary(task_id, t["target_id"])

    @app.post("/api/tasks/{task_id}/chat")
    async def chat(task_id: int, payload: dict[str, Any]):
        """Main-agent control: read state and apply human control actions."""
        action = payload.get("action")
        if action in ("pause", "resume", "terminate"):
            await control_task(task_id, {"action": action})
        elif payload.get("goal"):
            await add_goal(task_id, {"text": payload["goal"]})
        elif payload.get("hint"):
            await add_hint(task_id, {"text": payload["hint"]})
        return rt.report(task_id)

    @app.get("/api/tasks/{task_id}/inheritance")
    async def get_inheritance(task_id: int):
        return {"sources": rt.knowledge.inherited(task_id),
                "context": rt.knowledge.inherited_context(task_id)}

    @app.put("/api/tasks/{task_id}/inheritance")
    async def set_inheritance(task_id: int, payload: dict[str, Any]):
        try:
            sources = await rt.knowledge.link_inherited(task_id, payload.get("sources", []))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"sources": sources}

    # ---- dual-trajectory replay (§11) ----------------------------------

    @app.get("/api/tasks/{task_id}/replay")
    async def replay_trace(task_id: int):
        """Align agent decisions with device screenshots by step index."""
        steps = rt.evidence.steps(task_id)
        decisions = rt.guard_for(task_id).decisions
        by_step = {int(d.get("step_idx", -1)): d for d in decisions}
        activity = rt.store.query(
            "SELECT id, kind, payload, time FROM activity WHERE task_id=? AND kind IN"
            " ('planner_round','worker_error','worker_blocked','ask_operator','observation')"
            " ORDER BY id", (task_id,),
        )
        rows = []
        for s in steps:
            evs = [rt.evidence.evidence(e) for e in s.evidence_ids]
            shots = [e for e in evs if e and e["kind"] == "screenshot"]
            trees = [e for e in evs if e and e["kind"] == "tree"]
            dec = by_step.get(s.index, {})
            rows.append({
                "index": s.index, "intent_id": s.intent_id,
                "action": s.action.to_dict(), "before_screen": s.before_screen,
                "after_screen": s.after_screen,
                "gate_decision": dec.get("decision", s.gate_decision),
                "gate_rule": dec.get("rule", s.gate_rule),
                "screenshots": [{"id": e["id"], "hash": e["hash"], "path": e["path"]} for e in shots],
                "tree": trees[-1]["content"] if trees else "",
                "evidence_ids": s.evidence_ids,
                "time": s.time,
            })
        return {"task_id": task_id, "steps": rows, "decisions": decisions, "activity": activity}

    # ---- defects -------------------------------------------------------

    @app.get("/api/defects")
    async def list_defects(task_id: int | None = None):
        if task_id is None:
            return rt.store.query("SELECT * FROM defects ORDER BY id")
        return rt.defects.defects(task_id)

    @app.get("/api/defects/{did}")
    async def get_defect(did: int):
        d = rt.defects.defect(did)
        if not d:
            raise HTTPException(404, "defect not found")
        d["bindings"] = rt.exp.bindings(int(d["task_id"]), "defect", did)
        return d

    @app.post("/api/defects/{did}/triage")
    async def triage(did: int, payload: dict[str, Any]):
        await rt.store.execute("UPDATE defects SET disposition=? WHERE id=?",
                               (payload["disposition"], did))
        return {"ok": True}

    @app.post("/api/defects/{did}/retest")
    async def retest(did: int):
        """Deterministic replay retest: still_reproduces / fixed / inconclusive."""
        replayed = await rt.defects.verify_by_replay(did)
        conclusion = "still_reproduces" if replayed else "inconclusive"
        await rt.store.execute(
            "INSERT INTO activity(task_id, kind, payload, time) VALUES(?,?,?,?)",
            (int(rt.defects.defect(did)["task_id"]), "retest",
             rt.store._j({"defect_id": did, "conclusion": conclusion}),
             time.time()),
        )
        return {"replayed": replayed, "conclusion": conclusion}

    # ---- app graph -----------------------------------------------------

    @app.get("/api/app/targets/{tid}/screens")
    async def screens(tid: int):
        result = rt.app.screens(tid)
        for s in result:
            s["elements"] = rt.app.elements(int(s["id"]))
        return result

    @app.get("/api/app/targets/{tid}/transitions")
    async def transitions(tid: int):
        return rt.app.transitions(tid)

    @app.patch("/api/app/screens/{sid}")
    async def patch_screen(sid: int, payload: dict[str, Any]):
        fields = {k: v for k, v in payload.items() if k in ("route_template", "version")}
        if not fields:
            return {"ok": False}
        sets = ",".join(f"{k}=?" for k in fields)
        await rt.store.execute(f"UPDATE screens SET {sets} WHERE id=?",
                               tuple(fields.values()) + (sid,))
        return {"ok": True}

    # ---- approvals -----------------------------------------------------

    @app.get("/api/approvals")
    async def approvals(task_id: int | None = None):
        if task_id is None:
            return rt.store.query("SELECT * FROM approvals WHERE status='pending' ORDER BY id")
        return rt.guard_for(task_id).pending_approvals()

    @app.post("/api/approvals/{aid}/decide")
    async def decide(aid: int, payload: dict[str, Any]):
        row = rt.store.one("SELECT task_id FROM approvals WHERE id=?", (aid,))
        if not row:
            raise HTTPException(404, "approval not found")
        ok = await rt.guard_for(int(row["task_id"])).decide_approval(
            aid, bool(payload.get("approve")), payload.get("by", "human")
        )
        return {"ok": ok}

    @app.post("/api/approvals/batch-decide")
    async def batch_decide(payload: dict[str, Any]):
        """Batch approval is restricted to low-risk pending items (§10.2)."""
        ids = [int(x) for x in payload.get("ids", [])]
        approve = bool(payload.get("approve", False))
        if not ids:
            return {"updated": 0, "rejected": []}
        placeholders = ",".join("?" for _ in ids)
        rows = rt.store.query(
            f"SELECT id, task_id, risk_level FROM approvals WHERE id IN ({placeholders})"
            " AND status='pending'", tuple(ids),
        )
        updated, rejected = 0, []
        for r in rows:
            if r["risk_level"] != "low":
                rejected.append(r["id"])
                continue
            if await rt.guard_for(int(r["task_id"])).decide_approval(
                int(r["id"]), approve, payload.get("by", "human")
            ):
                updated += 1
        return {"updated": updated, "rejected": rejected}

    # ---- evidence & knowledge -----------------------------------------

    @app.get("/api/evidence/{eid}")
    async def evidence(eid: int):
        ev = rt.evidence.evidence(eid)
        if not ev:
            raise HTTPException(404, "evidence not found")
        return ev

    @app.get("/api/evidence/{eid}/blob")
    async def evidence_blob(eid: int):
        ev = rt.evidence.evidence(eid)
        if not ev:
            raise HTTPException(404, "evidence not found")
        if ev["path"] and Path(ev["path"]).exists():
            return FileResponse(ev["path"], media_type="image/png")
        raise HTTPException(404, "evidence blob not found")

    @app.get("/api/lessons")
    async def list_lessons(product: str | None = None, feature: str | None = None):
        return rt.knowledge.lessons(product, feature)

    @app.post("/api/lessons")
    async def create_lesson(payload: dict[str, Any]):
        try:
            lid = await rt.knowledge.add_lesson(
                product=payload.get("product", ""), feature=payload.get("feature", ""),
                trigger=payload["trigger"], action=payload["action"],
                kind=payload["kind"], evidence=payload["evidence"],
                inject_mode=payload.get("inject_mode", "record_only"),
            )
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return {"id": lid}

    @app.patch("/api/lessons/{lid}")
    async def patch_lesson(lid: int, payload: dict[str, Any]):
        ok = await rt.knowledge.set_inject_mode(lid, payload.get("inject_mode", ""))
        if not ok:
            raise HTTPException(400, "unknown lesson or invalid mode")
        return {"ok": True}

    @app.get("/api/templates")
    async def list_templates():
        return rt.knowledge.templates()

    @app.post("/api/templates")
    async def save_template(payload: dict[str, Any]):
        try:
            tid = await rt.knowledge.save_template(
                name=payload["name"], goal=payload["goal"],
                description=payload.get("description", ""),
                dimensions=payload.get("dimensions"), budget=payload.get("budget"),
                constraints=payload.get("constraints"), guard_rules=payload.get("guard_rules"),
            )
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return {"id": tid}

    @app.get("/api/skills")
    async def list_skills():
        return {"skills": rt.knowledge.skills(), "mcp": rt.knowledge.mcp_services()}

    @app.post("/api/mcp/unlock")
    async def unlock_mcp(payload: dict[str, Any]):
        return rt.knowledge.unlock_mcp(payload.get("names", []))

    # ---- static UI -----------------------------------------------------

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    return app
