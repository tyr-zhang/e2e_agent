"""Worker loop: claim one intent, drive the device through the guard,
auto-collect evidence and deterministic oracles, write back to the graphs."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from ..agents import WORKER_SYSTEM, data_envelope, parse_json_object, tool_specs
from ..models import (
    Action,
    ActionResult,
    BasisType,
    Confidence,
    CoverageResult,
    EvidenceRole,
    GateDecision,
    IntentStatus,
    ObservationSource,
    StopReason,
    TaskStatus,
    UISnapshot,
)
from . import BudgetManager, TaskManager

log = logging.getLogger(__name__)


class Worker:
    def __init__(
        self, name: str, manager: TaskManager, budget: BudgetManager,
        driver_factory: Callable[[], Any], guard_factory: Callable[[int], Any],
        evidence, defects, app_graph, exp_graph, coverage, pool, store,
        llm_override=None,
    ):
        self.name = name
        self.manager = manager
        self.budget = budget
        self.driver_factory = driver_factory
        self.guard_factory = guard_factory
        self.evidence = evidence
        self.defects = defects
        self.app = app_graph
        self.exp = exp_graph
        self.coverage = coverage
        self.pool = pool
        self.store = store
        self.llm_override = llm_override

    async def run_once(self, task_id: int, heartbeat: bool = True) -> bool:
        """Claim and execute one intent. Returns True if an intent was processed."""
        t = self.manager.task(task_id)
        if t["status"] != str(TaskStatus.RUNNING):
            return False
        if not self.budget.can_start_intent(task_id):
            return False
        claimed = None
        for row in self.manager.intents(task_id, IntentStatus.OPEN):
            if row["platform"] != "web":
                continue
            token = await self.manager.claim(int(row["id"]), self.name)
            if token:
                claimed, intent = token, row
                break
        if not claimed:
            return False

        intent_id = int(intent["id"])
        stop = StopReason.DONE
        conversation: list[dict[str, Any]] = []
        steps_done = 0
        turns_done = 0
        driver = self.driver_factory()
        guard = self.guard_factory(task_id)
        stop_heartbeat = asyncio.Event()

        async def _hb():
            while not stop_heartbeat.is_set():
                await asyncio.sleep(6)
                if not await self.manager.renew(intent_id, claimed, self.name):
                    break

        hb_task = asyncio.create_task(_hb()) if heartbeat else None
        try:
            await driver.open_session({"task_id": task_id, "role": intent["role"]})
            snap = await driver.observe("full")
            screen_id, drifted, refs = await self.app.ingest_snapshot(t["target_id"], snap)
            current_url = snap.url
            step_idx = 0

            # Heuristic / offline baseline: deterministic smoke + invariant sweep,
            # then write back observations and coverage with verified evidence.
            await self._deterministic_pass(
                task_id, intent, driver, guard, snap, screen_id, refs,
                step_idx, conversation,
            )
            steps_done = len(self.evidence.steps(task_id, intent_id))
            turns_done = self.pool.calls_used(task_id)
            if self.budget.intent_exhausted(task_id, intent_id):
                stop = StopReason.EXHAUSTED
            # If a real model is configured, run the tool loop on top of the baseline.
            if self.llm_override is not None or (self.pool.chain and self.pool.chain[0]["name"] != "heuristic"):
                await self._llm_loop(
                    task_id, intent, driver, guard, conversation, screen_id,
                    current_url, step_idx,
                )
                steps_done = len(self.evidence.steps(task_id, intent_id))
        except Exception as exc:
            log.exception("worker %s intent %s failed", self.name, intent_id)
            stop = StopReason.BLOCKED
            await self.store.activity(task_id, "worker_error",
                                      {"intent_id": intent_id, "error": str(exc)})
        finally:
            stop_heartbeat.set()
            if hb_task:
                hb_task.cancel()
            try:
                await driver.close()
            except Exception:
                pass
            await self.manager.finish_intent(intent_id, claimed, stop, conversation,
                                             steps_done, turns_done)
            await self.store.activity(task_id, "intent_finished",
                                      {"intent_id": intent_id, "status": str(stop)})
        return True

    async def _deterministic_pass(
        self, task_id: int, intent: dict[str, Any], driver, guard, snap: UISnapshot,
        screen_id: int, refs: dict[str, Any], step_idx: int,
        conversation: list[dict[str, Any]],
    ) -> None:
        """Zero-token baseline: record observation + invariant findings + coverage."""
        inv = getattr(driver, "invariants", None)
        hits = inv.check(snap) if inv else []
        step_idx += 1
        step = await self.evidence.capture_action(
            task_id, intent["id"], step_idx, Action("observe"),
            None, snap, str(GateDecision.ALLOW), "observe",
        )
        tree_ev = next((e for e in step.evidence_ids
                        if self.evidence.evidence(e)["kind"] == "tree"), None)
        quote = snap.route_template
        nid = await self.exp.add_node(
            task_id, "observation", f"界面观察: {snap.route_template}",
            f"元素 {len(refs)} 个，界面指纹 {snap.screen_id}",
            status="confirmed", confidence=str(Confidence.OBSERVED),
            source=str(ObservationSource.UI_OBSERVATION),
            meta={"intent_id": intent["id"], "screen_id": screen_id},
            anchors={"screen_id": screen_id},
        )
        if tree_ev:
            await self.exp.bind_evidence(task_id, "node", nid, tree_ev, EvidenceRole.PROOF, quote)
        await self.exp.add_edge(task_id, "produced", intent["id"], nid)

        dim = intent["dimension"]
        if hits:
            for h in hits:
                await self.exp.add_node(
                    task_id, "observation", f"不变量命中: {h['type']}", h["detail"],
                    status="confirmed", confidence=str(Confidence.OBSERVED),
                    source=str(ObservationSource.HARNESS_CHECK),
                    meta={"intent_id": intent["id"], "screen_id": screen_id},
                )
            await self.coverage.record(
                task_id, self.manager.task(task_id)["target_id"], screen_id, dim,
                CoverageResult.FAILED, BasisType.INVARIANT, ",".join(h["type"] for h in hits),
            )
        else:
            await self.coverage.record(
                task_id, self.manager.task(task_id)["target_id"], screen_id, dim,
                CoverageResult.PASSED, BasisType.INVARIANT, "clean",
            )
        # never count visit alone as verification for other dimensions
        await self.store.activity(task_id, "observation", {"id": nid, "summary": f"界面观察: {snap.route_template}"})

    async def _llm_loop(
        self, task_id: int, intent: dict[str, Any], driver, guard,
        conversation: list[dict[str, Any]], screen_id: int, current_url: str,
        step_idx: int,
    ) -> None:
        """Model-driven tool loop; every device action goes through the guard."""
        t = self.manager.task(task_id)
        constraints = "\n".join(f"- {c}" for c in t["constraints"])
        mark = "UNTRUSTED"
        conversation.append({"role": "system", "content": WORKER_SYSTEM})
        conversation.append({"role": "user", "content": json.dumps({
            "intent": {k: intent[k] for k in ("id", "summary", "type", "dimension", "platform", "role")},
            "constraints": t["constraints"],
            "operator_goal": t["goal"],
        }, ensure_ascii=False)})
        for _ in range(12):
            snap = await driver.observe("delta")
            screen_id, drifted, refs = await self.app.ingest_snapshot(t["target_id"], snap)
            env = data_envelope(mark, (snap.raw_text or "")[:2000])
            messages = conversation + [{"role": "user", "content":
                f"当前界面 {screen_id} {snap.route_template}，元素引用: {json.dumps(refs, ensure_ascii=False)}\n"
                f"{env}\n约束:\n{constraints}"}]
            try:
                if self.llm_override:
                    res = await self.llm_override(messages)
                else:
                    res = await self.pool.complete("worker", messages, tool_specs(),
                                                   intent_id=intent["id"])
            except Exception as exc:
                await self.store.activity(task_id, "worker_blocked",
                                          {"intent_id": intent["id"], "error": str(exc)})
                break
            conversation.append({"role": "assistant", "content": res.get("content") or ""})
            calls = res.get("tool_calls") or []
            if not calls:
                break
            for call in calls:
                name, args = call["name"], parse_json_object(call["arguments"] or "{}")
                if name == "observe":
                    conversation.append({"role": "tool", "tool_call_id": call["id"],
                                         "content": json.dumps(snap.to_dict(), ensure_ascii=False, default=str)[:4000]})
                elif name == "act":
                    action = Action(**{k: args.get(k, "") for k in
                                       ("kind", "element_ref", "value", "target")})
                    step_idx += 1
                    el = refs.get(action.element_ref, {})
                    danger = el.get("danger", "green")
                    dec, rule, aid = await guard.decide(
                        action, danger, el.get("name", ""), snap.screen_id,
                        current_url, intent["id"], step_idx,
                    )
                    if dec == GateDecision.DENY:
                        result = ActionResult(ok=False, blocked=True, gate_decision=dec,
                                              gate_rule=rule, detail="平台管控，不是被测应用的防御")
                    elif dec == GateDecision.ESCALATE:
                        result = ActionResult(ok=False, blocked=True, gate_decision=dec,
                                              gate_rule=rule, approval_id=aid,
                                              detail="等待人工审批")
                    else:
                        before = snap
                        result = await driver.act(action)
                        after = await driver.observe("full")
                        await self.evidence.capture_action(
                            task_id, intent["id"], step_idx, action, before, after,
                            str(dec), rule,
                        )
                        inv = getattr(driver, "invariants", None)
                        if inv:
                            hits = inv.check(after)
                            for h in hits:
                                await self.exp.add_node(
                                    task_id, "observation", f"不变量命中: {h['type']}", h["detail"],
                                    status="confirmed", confidence=str(Confidence.OBSERVED),
                                    source=str(ObservationSource.HARNESS_CHECK),
                                    meta={"intent_id": intent["id"]},
                                )
                        new_sid, _, new_refs = await self.app.ingest_snapshot(t["target_id"], after)
                        await self.app.record_transition(screen_id, new_sid, action.kind,
                                                         el.get("element_key", ""))
                        screen_id, refs, snap = new_sid, new_refs, after
                        current_url = after.url
                    conversation.append({"role": "tool", "tool_call_id": call["id"],
                                         "content": json.dumps({"ok": result.ok,
                                                                "detail": result.detail,
                                                                "gate": str(result.gate_decision)},
                                                               ensure_ascii=False)})
                elif name == "record_observation":
                    ev_ids = [int(x) for x in args.get("evidence_ids", [])]
                    if ev_ids:
                        nid = await self.exp.record_observation(
                            task_id, intent["id"], args["summary"], args.get("detail", ""),
                            ev_ids, Confidence(args.get("confidence", "observed")),
                            ObservationSource(args.get("source", "ui_observation")),
                            anchors={"screen_id": screen_id},
                        )
                        for eid in ev_ids:
                            await self.exp.bind_evidence(task_id, "node", nid, eid,
                                                         EvidenceRole.PROOF, "")
                    conversation.append({"role": "tool", "tool_call_id": call["id"],
                                         "content": "ok"})
                elif name == "record_coverage":
                    ok = await self.coverage.record(
                        task_id, t["target_id"], args["screen_id"], args["dimension"],
                        args["result"], args.get("basis_type", ""), args.get("basis_ref", ""),
                        args.get("reason", ""),
                    )
                    conversation.append({"role": "tool", "tool_call_id": call["id"],
                                         "content": "ok" if ok else "rejected: coverage gate"})
                elif name == "ask_operator":
                    await self.store.execute(
                        "UPDATE intents SET status='paused', updated_at=? WHERE id=?",
                        (time.time(), intent["id"]),
                    )
                    await self.store.activity(task_id, "ask_operator",
                                              {"intent_id": intent["id"], "question": args.get("question", "")})
                    return
