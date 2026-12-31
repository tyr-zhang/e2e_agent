"""Runtime orchestrator: planner loop, N worker loops, claim sweep, budget wrap-up."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

from ..agents import JUDGE_SYSTEM, Planner, parse_json_object
from ..drivers.browser import BrowserDriver
from ..evidence import DefectService, EvidenceStore
from ..graph import AppGraph, CoverageLedger, ExplorationGraph
from ..knowledge import KnowledgeBase
from ..llm import ProviderPool
from ..models import Action, Budget, TaskStatus
from ..safety import Guard
from ..storage import Store
from . import BudgetManager, TaskManager
from .worker import Worker


class Runtime:
    def __init__(self, store: Store, evidence_dir: str | None = None,
                 driver_factory: Callable[[], Any] | None = None,
                 llm_override: Callable | None = None):
        self.store = store
        self.app = AppGraph(store)
        self.exp = ExplorationGraph(store)
        self.coverage = CoverageLedger(store)
        self.evidence = EvidenceStore(store, evidence_dir)
        self.defects = DefectService(store, self.evidence)
        self.pool = ProviderPool(store)
        self.knowledge = KnowledgeBase(store)
        self.manager = TaskManager(store, self.app, self.exp, self.coverage,
                                   self.evidence, self.defects, self.pool)
        self.budget = BudgetManager(store, self.pool, Budget())
        self.planner = Planner(self.manager, self.budget, self.pool, store)
        self.driver_factory = driver_factory
        self.llm_override = llm_override
        self._tasks: dict[int, asyncio.Task] = {}
        self._dirty: dict[int, asyncio.Event] = {}
        self._stops: dict[int, asyncio.Event] = {}

    def budget_for(self, task_id: int) -> BudgetManager:
        t = self.manager.task(task_id)
        return BudgetManager(self.store, self.pool, t["budget"])

    def guard_for(self, task_id: int, judge_fn=None) -> Guard:
        t = self.manager.task(task_id)
        target = self.app.get_target(t["target_id"])
        return Guard(self.store, task_id, t["target_id"], target["env_level"],
                     target["scope"], judge_fn=judge_fn)

    def make_driver(self, task_id: int):
        if self.driver_factory:
            return self.driver_factory()
        t = self.manager.task(task_id)
        target = self.app.get_target(t["target_id"])
        guard = self.guard_for(task_id)
        roles = target["roles"]
        if t["role"] in roles and "password" not in roles[t["role"]]:
            import os
            env_name = roles[t["role"]].get("password_env", "")
            roles = {k: dict(v) for k, v in roles.items()}
            if env_name:
                roles[t["role"]]["password"] = os.environ.get(env_name, "")
        return BrowserDriver(
            base_url=target["entry"], role=t["role"], roles=roles,
            scope=target["scope"], network_blocker=guard.check_network,
        )

    def make_judge(self, task_id: int):
        import secrets

        from ..agents import data_envelope

        async def judge(action: Action, name: str, screen_id: str) -> dict[str, str]:
            mark = secrets.token_hex(4)
            msg = [
                {"role": "system", "content": JUDGE_SYSTEM},
                {"role": "user", "content": data_envelope(mark, json.dumps({
                    "action": action.to_dict(), "element": name, "screen_id": screen_id,
                }, ensure_ascii=False))},
            ]
            res = await self.pool.complete("judge", msg, effort="low")
            return {k: v for k, v in parse_json_object(res.get("content") or "").items()
                    if v in ("yes", "no", "uncertain")}
        return judge

    def make_worker(self, task_id: int, name: str) -> Worker:
        return Worker(
            name, self.manager, self.budget_for(task_id),
            driver_factory=lambda: self.make_driver(task_id),
            guard_factory=lambda tid: self.guard_for(tid, self.make_judge(tid)
                                                    if self.pool.chain and self.pool.chain[0]["name"] != "heuristic" else None),
            evidence=self.evidence, defects=self.defects,
            app_graph=self.app, exp_graph=self.exp, coverage=self.coverage,
            pool=self.pool, store=self.store, llm_override=self.llm_override,
        )

    async def notify_change(self, task_id: int) -> None:
        ev = self._dirty.get(task_id)
        if ev:
            ev.set()

    async def start_task(self, task_id: int, workers: int = 1, planner: bool = True) -> None:
        if task_id in self._tasks:
            return
        stop = asyncio.Event()
        dirty = asyncio.Event()
        self._stops[task_id] = stop
        self._dirty[task_id] = dirty
        self._tasks[task_id] = asyncio.create_task(
            self._run_task(task_id, workers, planner, stop, dirty)
        )

    async def stop_task(self, task_id: int) -> None:
        ev = self._stops.get(task_id)
        if ev:
            ev.set()
        t = self._tasks.pop(task_id, None)
        if t:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

    async def run_task_until_done(self, task_id: int, max_rounds: int = 40,
                                  workers: int = 1) -> dict[str, Any]:
        """Bounded synchronous-style execution used by CLI and tests."""
        await self.start_task(task_id, workers=workers)
        try:
            for _ in range(max_rounds):
                t = self.manager.task(task_id)
                if t["status"] != str(TaskStatus.RUNNING):
                    break
                await asyncio.sleep(0.15)
                # stop if no open/running intents and no pending goals
                intents = self.manager.intents(task_id)
                goals = self.exp.goals(task_id)
                if not [i for i in intents if i["status"] in ("open", "running")] \
                        and not [g for g in goals if g["status"] == "pending"]:
                    await self.store.execute(
                        "UPDATE tasks SET status='completed', updated_at=? WHERE id=?",
                        (time.time(), task_id),
                    )
                    break
            return self.report(task_id)
        finally:
            await self.stop_task(task_id)

    async def _run_task(self, task_id: int, workers: int, use_planner: bool,
                        stop: asyncio.Event, dirty: asyncio.Event) -> None:
        await self.knowledge.register_defaults()
        await self.planner.run_round(task_id, "initial", lessons=self.lessons_for(task_id))
        worker_objs = [self.make_worker(task_id, f"worker-{i}") for i in range(max(1, workers))]
        last_planner = time.time()
        last_sweep = time.time()
        while not stop.is_set():
            t = self.manager.task(task_id)
            if t["status"] != str(TaskStatus.RUNNING):
                break
            now = time.time()
            if now - last_sweep >= 15:
                await self.manager.sweep_leases(task_id)
                for a in self.guard_for(task_id).expired_approvals():
                    await self.guard_for(task_id).decide_approval(
                        int(a["id"]), False, source="system"
                    )
                last_sweep = now
            did = False
            for w in worker_objs:
                if await w.run_once(task_id):
                    did = True
                    dirty.set()
            if use_planner and (dirty.is_set() or now - last_planner >= 120):
                dirty.clear()
                await asyncio.sleep(0.8)  # debounce
                if not stop.is_set():
                    await self.planner.run_round(task_id,
                                                 "graph_change" if dirty.is_set() else "heartbeat",
                                                 lessons=self.lessons_for(task_id))
                last_planner = time.time()
            if not did:
                await asyncio.sleep(0.2)
            if self.budget_for(task_id).in_reserve(task_id):
                await self.planner.wrapup(task_id)
                break
        for a in self.guard_for(task_id).expired_approvals():
            await self.guard_for(task_id).decide_approval(int(a["id"]), False, source="system")

    def lessons_for(self, task_id: int) -> str:
        t = self.manager.task(task_id)
        target = self.app.get_target(t["target_id"])
        product = self.store.one("SELECT name FROM products WHERE id=?", (target["product_id"],))
        name = product["name"] if product else ""
        return self.knowledge.injectable(name)

    async def create_task_from_template(
        self, template_name: str, target_id: int, role: str = "customer",
        goal: str | None = None, inherited_from: list[int] | None = None,
    ) -> int:
        tmpl = self.knowledge.template(template_name)
        if not tmpl:
            raise KeyError(f"unknown template {template_name}")
        task_id = await self.manager.create_task(
            goal=goal or tmpl["goal"], description=tmpl["description"],
            target_id=target_id, role=role, constraints=tmpl["constraints"],
            budget=Budget(**tmpl["budget"]),
        )
        if inherited_from:
            await self.knowledge.link_inherited(task_id, inherited_from)
        await self.store.activity(task_id, "template_applied", {"template": template_name})
        return int(task_id)

    def report(self, task_id: int) -> dict[str, Any]:
        t = self.manager.task(task_id)
        cov = self.coverage.summary(task_id, t["target_id"])
        return {
            "task": {"id": task_id, "goal": t["goal"], "status": t["status"],
                     "coverage_complete": bool(t["coverage_complete"])},
            "goals": self.exp.goals(task_id),
            "intents": [i["status"] for i in self.manager.intents(task_id)],
            "observations": self.exp.nodes(task_id, "observation"),
            "defects": self.defects.defects(task_id),
            "coverage": cov,
            "approvals": self.guard_for(task_id).pending_approvals(),
            "usage": {"tokens": self.pool.tokens_used(task_id),
                      "calls": self.pool.calls_used(task_id)},
        }
