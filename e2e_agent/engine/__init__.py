"""Engine: task lifecycle, intent state machine with leases, budgets,
planner/worker loops, claim sweep, wrap-up and human-in-the-loop control.

Deterministic code owns state transitions, claim fencing and budget accounting;
the model only proposes intents, observations and defects.
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any

from ..evidence import DefectService, EvidenceStore
from ..graph import AppGraph, CoverageLedger, ExplorationGraph
from ..llm import ProviderPool
from ..models import (
    Budget,
    Confidence,
    Dimension,
    IntentStatus,
    IntentType,
    ObservationSource,
    ObservationStatus,
    Platform,
    SideEffects,
    StopReason,
    TaskStatus,
)
from ..storage import Store

LEASE_SECONDS = 90.0
HEARTBEAT_SECONDS = 15.0
DEBOUNCE_SECONDS = 0.8
RESERVE_TOKENS = 20000
RESERVE_TURNS = 2

INTENT_TYPES = {str(t) for t in IntentType}
DIMENSIONS = {str(d) for d in Dimension}
PLATFORMS = {str(p) for p in Platform}
PLANNER_INTENT_TYPES = {str(IntentType.EXPLORE), str(IntentType.MAP)}
WRITE_INTENTS = {str(IntentType.EXPLORE), str(IntentType.MAP)}


def normalize_summary(text: str) -> str:
    """Normalize intent summary for stagnation detection (§6.5)."""
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", text.lower())).strip()


class BudgetManager:
    def __init__(self, store: Store, pool: ProviderPool, budget: Budget):
        self.store = store
        self.pool = pool
        self.budget = budget

    def used(self, task_id: int, intent_id: int | None = None) -> dict[str, float]:
        sql = "SELECT SUM(input_tokens+output_tokens) AS tok, COUNT(*) AS turns FROM usage WHERE task_id=?"
        params: list[Any] = [task_id]
        if intent_id is not None:
            sql += " AND intent_id=?"
            params.append(intent_id)
        row = self.store.one(sql, tuple(params))
        actions = self.store.one(
            "SELECT COUNT(*) AS c FROM steps WHERE task_id=? AND gate_decision='allow'", (task_id,)
        )
        return {"tokens": int(row["tok"] or 0), "turns": int(row["turns"] or 0),
                "actions": int(actions["c"] or 0)}

    def remaining(self, task_id: int) -> dict[str, float]:
        u = self.used(task_id)
        return {
            "tokens": max(0, self.budget.max_tokens - u["tokens"]),
            "turns": max(0, self.budget.max_turns - u["turns"]),
            "actions": max(0, self.budget.max_actions - u["actions"]),
        }

    def in_reserve(self, task_id: int) -> bool:
        r = self.remaining(task_id)
        return r["tokens"] <= max(0.05 * self.budget.max_tokens, RESERVE_TOKENS) or \
            r["turns"] <= max(0.05 * self.budget.max_turns, RESERVE_TURNS)

    def effective_intent_budget(self, task_id: int) -> Budget:
        r = self.remaining(task_id)
        return Budget(
            max_tokens=min(self.budget.max_tokens, max(0, int(r["tokens"] - RESERVE_TOKENS))),
            max_turns=min(self.budget.max_turns, max(0, int(r["turns"] - RESERVE_TURNS))),
            max_actions=min(self.budget.max_actions, int(r["actions"])),
            max_seconds=self.budget.max_seconds,
        )

    def can_start_intent(self, task_id: int) -> bool:
        r = self.remaining(task_id)
        est = self.estimate_intent_cost(task_id)
        return r["tokens"] > est["tokens"] + RESERVE_TOKENS and r["turns"] > est["turns"] + RESERVE_TURNS

    def estimate_intent_cost(self, task_id: int) -> dict[str, float]:
        rows = self.store.query(
            "SELECT i.id FROM intents i WHERE i.task_id=? AND i.status IN ('done','exhausted','blocked')",
            (task_id,),
        )
        if not rows:
            return {"tokens": 8000, "turns": 5}
        tok, turns = [], []
        for r in rows:
            u = self.used(task_id, r["id"])
            if u["turns"] > 0:
                tok.append(u["tokens"])
                turns.append(u["turns"])
        if not tok:
            return {"tokens": 8000, "turns": 5}
        return {"tokens": sum(tok) / len(tok), "turns": sum(turns) / len(turns)}

    def intent_exhausted(self, task_id: int, intent_id: int) -> bool:
        u = self.used(task_id, intent_id)
        b = self.effective_intent_budget(task_id)
        return u["tokens"] >= b.max_tokens or u["turns"] >= b.max_turns or u["actions"] >= b.max_actions


class TaskManager:
    """Task creation, goal decomposition, intent issuance, leases and control."""

    def __init__(
        self, store: Store, app_graph: AppGraph, exp_graph: ExplorationGraph,
        coverage: CoverageLedger, evidence: EvidenceStore, defects: DefectService,
        pool: ProviderPool,
    ):
        self.store = store
        self.app = app_graph
        self.exp = exp_graph
        self.coverage = coverage
        self.evidence = evidence
        self.defects = defects
        self.pool = pool

    async def create_task(
        self, goal: str, description: str, target_id: int, role: str = "customer",
        constraints: list[str] | None = None, budget: Budget | None = None,
        goals: list[str] | None = None,
    ) -> int:
        now = time.time()
        b = budget or Budget()
        tid = await self.store.execute(
            "INSERT INTO tasks(goal, description, target_id, role, constraints, budget, status,"
            " coverage_complete, created_at, updated_at) VALUES(?,?,?,?,?,?,'running',1,?,?)",
            (goal, description, target_id, role, self.store._j(constraints or []),
             self.store._j({"max_tokens": b.max_tokens, "max_turns": b.max_turns,
                            "max_actions": b.max_actions, "max_seconds": b.max_seconds}),
             now, now),
        )
        await self.pool.register_defaults(tid)
        for c in constraints or []:
            await self.store.execute("INSERT INTO constraints(task_id, text) VALUES(?,?)", (tid, c))
        await self.exp.add_node(
            tid, "root", f"原始观察: {goal}", description,
            status="active", confidence=str(Confidence.OBSERVED),
            source=str(ObservationSource.OPERATOR_INPUT),
        )
        goal_texts = goals or self.decompose_goal(goal, constraints or [])
        for g in goal_texts:
            await self.exp.add_goal(tid, g)
        await self.store.activity(tid, "task_created", {"goal": goal, "goal_count": len(goal_texts)})
        return int(tid)

    @staticmethod
    def decompose_goal(goal: str, constraints: list[str]) -> list[str]:
        """Round 0: split the operator goal into verifiable goals (§6.2)."""
        parts = [p.strip() for p in re.split(r"[；;\n]+", goal) if p.strip()]
        return parts or [goal]

    def task(self, task_id: int) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not row:
            raise KeyError(f"unknown task {task_id}")
        row["constraints"] = self.store._u(row["constraints"], [])
        row["budget"] = Budget(**self.store._u(row["budget"], {}))
        return row

    async def control(self, task_id: int, action: str) -> bool:
        status = {"pause": TaskStatus.PAUSED, "resume": TaskStatus.RUNNING,
                  "terminate": TaskStatus.TERMINATED}.get(action)
        if not status:
            return False
        n = await self.store.execute_cond(
            "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
            (str(status), time.time(), task_id),
        )
        await self.store.activity(task_id, f"task_{action}", {})
        return n == 1

    async def issue_intent(self, task_id: int, data: dict[str, Any],
                           source: str = "planner", parent_ids: list[int] | None = None) -> int | None:
        """Validate closed enums, anchors, side effects and dedup before issuing."""
        summary = str(data.get("summary") or "").strip()
        if not summary:
            return None
        itype = str(data.get("type") or IntentType.EXPLORE)
        dim = str(data.get("dimension") or Dimension.SMOKE)
        platform = str(data.get("platform") or Platform.WEB)
        if itype not in INTENT_TYPES or dim not in DIMENSIONS or platform not in PLATFORMS:
            return None
        if source == "planner" and itype not in PLANNER_INTENT_TYPES:
            return None
        anchors = data.get("anchors") or {}
        if self.app.validate_anchors(anchors):
            return None
        target = self.task(task_id)
        env = self.app.get_target(target["target_id"])["env_level"]
        side = str(data.get("side_effects") or SideEffects.READ)
        if env == "production" and side == str(SideEffects.WRITE):
            return None
        # anchor-driven side-effect escalation
        for eid in anchors.get("element_ids", []):
            el = self.app.element(int(eid))
            if el and el["danger"] == "red":
                side = str(SideEffects.WRITE)
        # duplicate open/running intent check
        dup = self.store.one(
            "SELECT id FROM intents WHERE task_id=? AND status IN ('open','running')"
            " AND summary=? AND dimension=? AND platform=?",
            (task_id, summary, dim, platform),
        )
        if dup:
            return None
        pid = parent_ids or [int(p) for p in data.get("parent_ids", []) if str(p).isdigit()]
        now = time.time()
        iid = await self.store.execute(
            "INSERT INTO intents(task_id, summary, type, dimension, platform, role, anchors,"
            " requirements, side_effects, data, parent_ids, priority, status, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?)",
            (task_id, summary, itype, dim, platform, str(data.get("role") or target["role"]),
             self.store._j(anchors), self.store._j(data.get("requirements") or []),
             side, self.store._j(data.get("data") or {}), self.store._j(pid),
             int(data.get("priority") or 5), now, now),
        )
        root = self.exp.root_node(task_id)
        if root:
            await self.exp.add_edge(task_id, "derived", int(root["id"]), int(iid))
        await self.store.activity(task_id, "intent_issued", {"intent_id": iid, "summary": summary})
        return int(iid)

    def intents(self, task_id: int, status: IntentStatus | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM intents WHERE task_id=?"
        params: list[Any] = [task_id]
        if status:
            sql += " AND status=?"
            params.append(str(status))
        rows = self.store.query(sql + " ORDER BY priority DESC, id", tuple(params))
        for r in rows:
            for k in ("anchors", "requirements", "data", "parent_ids", "conversation"):
                r[k] = self.store._u(r[k], {} if k in ("anchors", "data") else [])
        return rows

    def intent(self, intent_id: int) -> dict[str, Any] | None:
        row = self.store.one("SELECT * FROM intents WHERE id=?", (intent_id,))
        if row:
            for k in ("anchors", "requirements", "data", "parent_ids", "conversation"):
                row[k] = self.store._u(row[k], {} if k in ("anchors", "data") else [])
        return row

    async def claim(self, intent_id: int, worker: str) -> str | None:
        """Atomic claim with random token (§5.3)."""
        token = secrets.token_hex(12)
        now = time.time()
        n = await self.store.execute_cond(
            "UPDATE intents SET status='running', claim_token=?, claimed_by=?, lease_until=?,"
            " heartbeat_at=?, updated_at=? WHERE id=? AND status='open'",
            (token, worker, now + LEASE_SECONDS, now, now, intent_id),
        )
        return token if n == 1 else None

    async def renew(self, intent_id: int, token: str, worker: str) -> bool:
        now = time.time()
        return await self.store.execute_cond(
            "UPDATE intents SET lease_until=?, heartbeat_at=?, updated_at=? WHERE id=? AND"
            " claim_token=? AND claimed_by=? AND status='running'",
            (now + LEASE_SECONDS, now, now, intent_id, token, worker),
        ) == 1

    async def sweep_leases(self, task_id: int) -> int:
        """Requeue expired running intents; expire stale approvals (default deny)."""
        now = time.time()
        n = await self.store.execute_cond(
            "UPDATE intents SET status='open', claim_token=NULL, claimed_by=NULL, lease_until=0,"
            " updated_at=? WHERE task_id=? AND status='running' AND lease_until<?",
            (now, task_id, now),
        )
        return n

    async def finish_intent(self, intent_id: int, token: str, status: StopReason,
                            conversation: list[dict[str, Any]] | None = None,
                            steps_done: int = 0, turns_done: int = 0) -> bool:
        """Fenced write-back: a worker whose lease was taken over cannot write."""
        n = await self.store.execute_cond(
            "UPDATE intents SET status=?, stop_reason=?, claim_token=NULL, claimed_by=NULL,"
            " lease_until=0, conversation=?, steps_done=?, turns_done=?, updated_at=?"
            " WHERE id=? AND claim_token=? AND status='running'",
            (str(IntentStatus(status)), str(status), self.store._j(conversation or []),
             steps_done, turns_done, time.time(), intent_id, token),
        )
        return n == 1

    async def control_intent(self, intent_id: int, action: str, reason: str = "",
                             task_id: int | None = None) -> bool:
        mapping = {
            "pause": IntentStatus.PAUSED, "resume": IntentStatus.OPEN,
            "cancel": IntentStatus.STOPPED, "rerun": IntentStatus.OPEN,
        }
        st = mapping.get(action)
        if not st:
            return False
        row = self.intent(intent_id)
        if not row:
            return False
        if action == "cancel" and reason and task_id:
            await self.exp.add_node(
                task_id, "observation", f"意图取消: {reason}", reason,
                status=str(ObservationStatus.CONFIRMED),
                confidence=str(Confidence.OBSERVED),
                source=str(ObservationSource.OPERATOR_INPUT),
                meta={"intent_id": intent_id},
            )
        n = await self.store.execute_cond(
            "UPDATE intents SET status=?, stop_reason=?, claim_token=NULL, claimed_by=NULL,"
            " lease_until=0, updated_at=? WHERE id=?",
            (str(st), str(StopReason.STOPPED) if action == "cancel" else None,
             time.time(), intent_id),
        )
        return n == 1

    def stagnation_detected(self, task_id: int, summary: str,
                            new_evidence: bool = False) -> bool:
        if new_evidence:
            return False
        target = normalize_summary(summary)
        closed = self.store.query(
            "SELECT summary, stop_reason FROM intents WHERE task_id=? AND status IN ('done','exhausted','blocked')",
            (task_id,),
        )
        count = sum(1 for r in closed if normalize_summary(r["summary"]) == target)
        return count >= 3
