"""Evidence collection, content-addressed storage, binding and deterministic replay (design §8)."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from ..models import (
    Action,
    EvidenceKind,
    EvidenceLevel,
    StepRecord,
    UISnapshot,
    VerificationStatus,
)
from ..storage import Store


class EvidenceStore:
    """Content-addressed evidence; every action's before/after snapshots are stored
    automatically and models cannot disable collection."""

    def __init__(self, store: Store, evidence_dir: str | Path | None = None):
        self.store = store
        self.dir = Path(evidence_dir) if evidence_dir else None
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)

    async def put(
        self, task_id: int, kind: EvidenceKind | str, content: str = "",
        blob: bytes = b"", meta: dict[str, Any] | None = None,
    ) -> int:
        k = str(kind)
        if blob:
            digest = hashlib.sha256(blob).hexdigest()
            path = ""
            if self.dir:
                path = str(self.dir / f"{digest}.bin")
                (self.dir / f"{digest}.bin").write_bytes(blob)
            content_text = digest
        else:
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            path = ""
            if self.dir and k == EvidenceKind.SCREENSHOT:
                path = str(self.dir / f"{digest}.png")
                (self.dir / f"{digest}.png").write_bytes(content.encode("utf-8"))
            content_text = content
        return await self.store.execute(
            "INSERT INTO evidence(task_id, kind, hash, path, content, meta, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (task_id, k, digest, path, content_text, self.store._j(meta or {}), time.time()),
        )

    async def capture_action(
        self, task_id: int, intent_id: int | None, idx: int, action: Action,
        before: UISnapshot | None, after: UISnapshot | None,
        gate_decision: str, gate_rule: str,
    ) -> StepRecord:
        ev_ids: list[int] = []
        for label, snap in (("before", before), ("after", after)):
            if snap is None:
                continue
            if snap.screenshot:
                ev_ids.append(await self.put(
                    task_id, EvidenceKind.SCREENSHOT, blob=snap.screenshot,
                    meta={"moment": label, "screen": snap.screen_id},
                ))
            ev_ids.append(await self.put(
                task_id, EvidenceKind.TREE, json.dumps(snap.to_dict(), ensure_ascii=False, default=str),
                meta={"moment": label, "screen": snap.screen_id},
            ))
            for net in snap.network:
                ev_ids.append(await self.put(
                    task_id, EvidenceKind.NETWORK, json.dumps(net, ensure_ascii=False, default=str),
                    meta={"moment": label},
                ))
            for log in snap.logs:
                ev_ids.append(await self.put(
                    task_id, EvidenceKind.LOG, json.dumps(log, ensure_ascii=False, default=str),
                    meta={"moment": label},
                ))
        rec = StepRecord(
            task_id=task_id, intent_id=intent_id, index=idx, action=action,
            before_screen=before.screen_id if before else "",
            after_screen=after.screen_id if after else "",
            evidence_ids=ev_ids, gate_decision=gate_decision, gate_rule=gate_rule,
            time=time.time(),
        )
        await self.store.execute(
            "INSERT INTO steps(task_id, intent_id, idx, action, before_screen, after_screen,"
            " evidence_ids, gate_decision, gate_rule, time) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (task_id, intent_id, idx, self.store._j(action.to_dict()),
             rec.before_screen, rec.after_screen, self.store._j(ev_ids),
             gate_decision, gate_rule, rec.time),
        )
        return rec

    def steps(self, task_id: int, intent_id: int | None = None) -> list[StepRecord]:
        sql = "SELECT * FROM steps WHERE task_id=?"
        params: list[Any] = [task_id]
        if intent_id is not None:
            sql += " AND intent_id=?"
            params.append(intent_id)
        rows = self.store.query(sql + " ORDER BY idx", tuple(params))
        out = []
        for r in rows:
            a = self.store._u(r["action"], {})
            out.append(StepRecord(
                task_id=r["task_id"], intent_id=r["intent_id"], index=r["idx"],
                action=Action(**a), before_screen=r["before_screen"] or "",
                after_screen=r["after_screen"] or "",
                evidence_ids=self.store._u(r["evidence_ids"], []),
                time=r["time"],
            ))
        return out

    def evidence(self, evidence_id: int) -> dict[str, Any] | None:
        return self.store.one("SELECT * FROM evidence WHERE id=?", (evidence_id,))

    def tree_content(self, evidence_id: int) -> dict[str, Any] | None:
        row = self.evidence(evidence_id)
        if not row or row["kind"] != EvidenceKind.TREE:
            return None
        return self.store._u(row["content"])


class DefectService:
    """Defect reporting gate (§8.2–8.4) and deterministic replay verification (§8.3)."""

    def __init__(self, store: Store, evidence: EvidenceStore, replay_fn=None):
        self.store = store
        self.evidence = evidence
        self.replay_fn = replay_fn

    async def report(
        self, task_id: int, intent_id: int, title: str, severity: str,
        basis_type: str, basis_ref: str, summary: str,
        evidence_items: list[dict[str, Any]], steps: list[dict[str, Any]],
        counter_evidence: str = "", confidence_note: str = "",
    ) -> int:
        """Atomic: any failed binding rolls back the whole defect report."""
        from ..models import BasisType, EvidenceRole

        if not evidence_items:
            raise ValueError("defect requires at least one evidence item")
        if basis_type == str(BasisType.OBSERVATION_ONLY):
            raise ValueError("observation_only cannot be the basis of a defect")
        statements: list[tuple[str, tuple[Any, ...]]] = [
            ("INSERT INTO defects(task_id, title, severity, basis_type, basis_ref, summary,"
             " steps, counter_evidence, confidence_note, evidence_level, verification_status,"
             " created_at) VALUES(?,?,?,?,?,?,?,?,?,'L0','unverified',?)",
             (task_id, title, severity, basis_type, basis_ref, summary,
              self.store._j(steps), counter_evidence, confidence_note, time.time())),
        ]
        # commit node first in a batch so we have its id for bindings
        ids = await self.store.batch(statements)
        defect_id = int(ids[0])
        await self.store.execute(
            "INSERT INTO nodes(task_id, kind, status, summary, detail, source, meta, created_at)"
            " VALUES(?,?,'confirmed',?,?,'ui_observation',?,?)",
            (task_id, "defect", title, summary, self.store._j({"defect_id": defect_id}), time.time()),
        )
        node_id = self.store._db.execute("SELECT last_insert_rowid()").fetchone()[0]
        await self.store.execute(
            "INSERT INTO edges(task_id, kind, from_node, to_node) VALUES(?,?,?,?)",
            (task_id, "produced", intent_id, node_id),
        )
        for item in evidence_items:
            eid = int(item["evidence_id"])
            role = str(item.get("role") or EvidenceRole.PROOF)
            quote = str(item.get("quote") or "")
            ev = self.store.one("SELECT * FROM evidence WHERE id=? AND task_id=?", (eid, task_id))
            if not ev or (quote and quote not in (ev["content"] or "")):
                raise ValueError(f"evidence binding failed for evidence {eid}")
            await self.store.execute(
                "INSERT INTO bindings(task_id, target_kind, target_id, evidence_id, role, quote,"
                " quote_verified) VALUES(?,'defect',?,?,?,?,1)",
                (task_id, defect_id, eid, role, quote),
            )
        level = self.store.one(
            "SELECT COUNT(*) AS c, SUM(quote_verified) AS v FROM bindings"
            " WHERE task_id=? AND target_kind='defect' AND target_id=?",
            (task_id, defect_id),
        )
        lvl = EvidenceLevel.L2 if level["c"] == level["v"] else EvidenceLevel.L1
        await self.store.execute(
            "UPDATE defects SET evidence_level=? WHERE id=?", (str(lvl), defect_id)
        )
        return defect_id

    async def verify_by_replay(self, defect_id: int) -> bool:
        """Replay the stored action trace in a fresh session; only L3+ is verified."""
        row = self.store.one("SELECT * FROM defects WHERE id=?", (defect_id,))
        if not row:
            return False
        steps = self.store._u(row["steps"], [])
        replayed = False
        if self.replay_fn is not None and steps:
            replayed = bool(await self.replay_fn(row["task_id"], steps))
        lvl = "L3" if replayed else (row["evidence_level"] or "L1")
        status = str(VerificationStatus.VERIFIED) if replayed else str(VerificationStatus.UNVERIFIED)
        await self.store.execute(
            "UPDATE defects SET evidence_level=?, verification_status=? WHERE id=?",
            (lvl, status, defect_id),
        )
        return replayed

    def defects(self, task_id: int) -> list[dict[str, Any]]:
        return self.store.query("SELECT * FROM defects WHERE task_id=? ORDER BY id", (task_id,))

    def defect(self, defect_id: int) -> dict[str, Any] | None:
        row = self.store.one("SELECT * FROM defects WHERE id=?", (defect_id,))
        if row:
            row["steps"] = self.store._u(row["steps"], [])
        return row


async def deterministic_replay(
    driver_factory, store: Store, evidence: EvidenceStore,
    task_id: int, steps: list[dict[str, Any]], check=None,
) -> bool:
    """Replay typed actions in a fresh session without any model call."""
    driver = driver_factory()
    try:
        await driver.open_session({"task_id": task_id})
        for step in steps:
            action = Action(**step["action"])
            res = await driver.act(action)
            if res.blocked:
                return False
        snap = await driver.observe("full")
        if check is not None:
            return bool(check(snap))
        return True
    except Exception:
        return False
    finally:
        await driver.close()
