"""Dual graph: application graph (shared) + exploration graph (per task)."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from ..models import (
    Confidence,
    DangerLevel,
    EvidenceRole,
    ObservationSource,
    ObservationStatus,
    Platform,
    UISnapshot,
)
from ..storage import Store
from .coverage import CoverageLedger

__all__ = ["AppGraph", "CoverageLedger", "ExplorationGraph", "element_key",
           "screen_key", "templatize", "collapse_skeleton"]

_ID_SEGMENT = re.compile(r"^[0-9]+$")
_HEX_DASH = re.compile(r"^[0-9a-fA-F-]{8,}$")
_MIXED_ID = re.compile(r"^(?=.*[0-9])(?=.*[A-Za-z])[A-Za-z0-9_-]{8,}$")
_NUM_RE = re.compile(r"\d+")


def templatize(route: str, keep_query: list[str] | None = None) -> str:
    """Collapse dynamic URL segments to :id; drop origin and noise query params."""
    path = route.split("#", 1)[0]
    if "://" in path:
        path = path.split("://", 1)[1].split("/", 1)[-1]
        path = "/" + path
    if "?" in path:
        path, query = path.split("?", 1)
        keep = [kv for kv in query.split("&")
                if kv.split("=", 1)[0] in (keep_query or [])]
        if keep:
            path += "?" + "&".join(sorted(keep))
    segments = [s for s in path.split("/") if s]
    out = []
    for seg in segments:
        if _ID_SEGMENT.match(seg) or (_HEX_DASH.match(seg) and "-" in seg) or _MIXED_ID.match(seg):
            out.append(":id")
        else:
            out.append(seg)
    return "/" + "/".join(out)


def collapse_skeleton(tree: dict[str, Any] | None, strip_roles: list[str] | None = None) -> list[Any]:
    """Strip text/values, collapse consecutive same-shape siblings."""
    strip_roles = strip_roles or ["generic"]

    def walk(node: dict[str, Any]) -> list[Any]:
        role = node.get("role", "")
        if role in strip_roles:
            out: list[Any] = []
            for child in node.get("children", []) or []:
                out.extend(walk(child))
            return out
        entry: dict[str, Any] = {"role": role}
        if node.get("stable_id"):
            entry["id"] = node["stable_id"]
        if node.get("level") is not None:
            entry["level"] = node["level"]
        if role in {"banner", "main", "navigation", "contentinfo", "complementary", "form", "region"}:
            if node.get("name"):
                entry["landmark"] = node["name"]
        if role in {"textbox", "spinbutton", "checkbox", "radio", "combobox", "listbox", "searchbox"}:
            entry["field"] = True
        kids: list[Any] = []
        for child in node.get("children", []) or []:
            kids.extend(walk(child))
        collapsed: list[Any] = []
        for item in kids:
            if collapsed and isinstance(collapsed[-1], dict) and isinstance(item, dict) and collapsed[-1] == item:
                prev = collapsed.pop()
                collapsed.append((prev.get("role"), "N"))
                continue
            if collapsed and isinstance(collapsed[-1], tuple) and isinstance(item, dict) \
                    and collapsed[-1][0] == item.get("role"):
                continue
            collapsed.append(item)
        if collapsed:
            entry["children"] = collapsed
        return [entry]

    return walk(tree) if tree else []


def screen_key(platform: Platform | str, route_template: str, skeleton: list[Any]) -> str:
    """Program-computed screen identity (design §4.2)."""
    payload = json.dumps(
        {"p": str(platform), "u": route_template, "s": skeleton},
        sort_keys=True, ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def element_key(raw: dict[str, Any], index: int) -> tuple[str, str]:
    """Return (element_key, stability): role+stable_id > role+name > role+index."""
    role = raw.get("role") or raw.get("tag") or "generic"
    stable = raw.get("stable_id") or raw.get("testid") or ""
    if stable:
        return f"{role}:{stable}", "high"
    name = (raw.get("name") or "").strip()
    if name:
        return f"{role}:{_NUM_RE.sub(':num', name)}", "medium"
    return f"{role}:#{index}", "low"


def flatten_tree(node: dict[str, Any], out: list[dict[str, Any]]) -> None:
    out.append(node)
    for child in node.get("children", []) or []:
        flatten_tree(child, out)


class AppGraph:
    """Application graph: products → targets → features/screens/elements/transitions."""

    def __init__(self, store: Store):
        self.store = store

    async def ensure_product(self, name: str) -> int:
        row = self.store.one("SELECT id FROM products WHERE name=?", (name,))
        if row:
            return int(row["id"])
        return await self.store.execute("INSERT INTO products(name) VALUES(?)", (name,))

    async def ensure_target(
        self, product_name: str, platform: Platform | str, env_level: str,
        entry: str, scope: list[str] | None = None, roles: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
    ) -> int:
        pid = await self.ensure_product(product_name)
        row = self.store.one(
            "SELECT id FROM targets WHERE product_id=? AND platform=? AND env_level=? AND entry=?",
            (pid, str(platform), str(env_level), entry),
        )
        if row:
            return int(row["id"])
        return await self.store.execute(
            "INSERT INTO targets(product_id, platform, env_level, entry, scope, roles, config)"
            " VALUES(?,?,?,?,?,?,?)",
            (pid, str(platform), str(env_level), entry,
             self.store._j(scope or []), self.store._j(roles or {}), self.store._j(config or {})),
        )

    def get_target(self, target_id: int) -> dict[str, Any]:
        row = self.store.one("SELECT * FROM targets WHERE id=?", (target_id,))
        if not row:
            raise KeyError(f"unknown target {target_id}")
        row["scope"] = self.store._u(row["scope"], [])
        row["roles"] = self.store._u(row["roles"], {})
        row["config"] = self.store._u(row["config"], {})
        return row

    async def ensure_feature(self, target_id: int, name: str, source: str = "manual") -> int:
        row = self.store.one("SELECT id FROM features WHERE target_id=? AND name=?", (target_id, name))
        if row:
            return int(row["id"])
        return await self.store.execute(
            "INSERT INTO features(target_id, name, source) VALUES(?,?,?)", (target_id, name, source)
        )

    def screens(self, target_id: int) -> list[dict[str, Any]]:
        return self.store.query("SELECT * FROM screens WHERE target_id=? ORDER BY id", (target_id,))

    def screen(self, screen_id: int) -> dict[str, Any] | None:
        row = self.store.one("SELECT * FROM screens WHERE id=?", (screen_id,))
        if row:
            row["skeleton"] = self.store._u(row["skeleton"], [])
        return row

    def find_screen(self, target_id: int, fingerprint: str) -> dict[str, Any] | None:
        return self.store.one(
            "SELECT * FROM screens WHERE target_id=? AND fingerprint=?", (target_id, fingerprint)
        )

    def elements(self, screen_id: int) -> list[dict[str, Any]]:
        rows = self.store.query("SELECT * FROM elements WHERE screen_id=? ORDER BY id", (screen_id,))
        for row in rows:
            row["locator_chain"] = self.store._u(row["locator_chain"], [])
            row["form_info"] = self.store._u(row["form_info"], {})
        return rows

    def element(self, element_id: int) -> dict[str, Any] | None:
        row = self.store.one("SELECT * FROM elements WHERE id=?", (element_id,))
        if row:
            row["locator_chain"] = self.store._u(row["locator_chain"], [])
            row["form_info"] = self.store._u(row["form_info"], {})
        return row

    def find_element(self, screen_id: int, element_key_: str) -> dict[str, Any] | None:
        row = self.store.one(
            "SELECT * FROM elements WHERE screen_id=? AND element_key=?", (screen_id, element_key_)
        )
        if row:
            row["locator_chain"] = self.store._u(row["locator_chain"], [])
            row["form_info"] = self.store._u(row["form_info"], {})
        return row

    def transitions(self, target_id: int) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT t.* FROM transitions t JOIN screens s ON s.id=t.from_screen"
            " WHERE s.target_id=? ORDER BY t.id", (target_id,)
        )

    async def ingest_snapshot(
        self, target_id: int, snap: UISnapshot, keep_query: list[str] | None = None,
    ) -> tuple[int, bool, dict[str, Any]]:
        """Compute identity deterministically, upsert screen/elements.

        Returns (screen_id, drifted, element_ref_table). The model never
        invents screen or element ids — only raw observations.
        """
        snap.route_template = templatize(snap.route, keep_query)
        snap.skeleton = collapse_skeleton(snap.tree.to_dict())
        fp = screen_key(snap.platform, snap.route_template, snap.skeleton)
        snap.screen_id = fp
        now = time.time()
        existing = self.find_screen(target_id, fp)
        drifted = False
        if existing:
            screen_id = int(existing["id"])
            if existing["skeleton"] != self.store._j(snap.skeleton):
                drifted = True
            await self.store.execute(
                "UPDATE screens SET last_seen=?, version=? WHERE id=?",
                (now, int(existing["version"]) + (1 if drifted else 0), screen_id),
            )
        else:
            screen_id = await self.store.execute(
                "INSERT INTO screens(target_id, fingerprint, route_template, skeleton, version,"
                " first_seen, last_seen) VALUES(?,?,?,?,1,?,?)",
                (target_id, fp, snap.route_template, self.store._j(snap.skeleton), now, now),
            )
            drifted = True

        refs: dict[str, Any] = {}
        for idx, raw in enumerate(snap.elements):
            ekey, stability = element_key(raw, idx)
            locator = raw.get("locator_chain") or []
            danger = str(raw.get("danger") or DangerLevel.GREEN)
            row = self.find_element(screen_id, ekey)
            if row:
                eid = int(row["id"])
                if row["locator_chain"] != self.store._j(locator) or row["danger"] != danger:
                    await self.store.execute(
                        "UPDATE elements SET locator_chain=?, danger=?, stability=? WHERE id=?",
                        (self.store._j(locator), danger, stability, eid),
                    )
            else:
                eid = await self.store.execute(
                    "INSERT INTO elements(screen_id, element_key, role, name, stable_id,"
                    " stability, danger, locator_chain, form_info) VALUES(?,?,?,?,?,?,?,?,?)",
                    (screen_id, ekey, raw.get("role", "generic"), raw.get("name", ""),
                     raw.get("stable_id", ""), stability, danger,
                     self.store._j(locator), self.store._j(raw.get("form_info", {}))),
                )
            refs[raw.get("ref", f"e{idx}")] = {
                "element_id": eid, "element_key": ekey, "role": raw.get("role", "generic"),
                "name": raw.get("name", ""), "danger": danger, "stability": stability,
                "locator_chain": locator,
            }
        return screen_id, drifted, refs

    async def record_transition(self, from_screen: int, to_screen: int,
                                action_kind: str, element_key_: str = "") -> None:
        if from_screen == to_screen:
            return
        await self.store.execute(
            "INSERT OR IGNORE INTO transitions(from_screen, to_screen, action_kind, element_key)"
            " VALUES(?,?,?,?)",
            (from_screen, to_screen, action_kind, element_key_),
        )

    def validate_anchors(self, anchors: dict[str, Any]) -> list[str]:
        """Return list of invalid anchor references (empty list = all real)."""
        errors: []
        errors = []
        for sid in anchors.get("screen_ids", []):
            if not self.screen(int(sid)):
                errors.append(f"screen {sid}")
        for eid in anchors.get("element_ids", []):
            if not self.element(int(eid)):
                errors.append(f"element {eid}")
        fid = anchors.get("feature_id")
        if fid and not self.store.one("SELECT id FROM features WHERE id=?", (int(fid),)):
            errors.append(f"feature {fid}")
        return errors


class ExplorationGraph:
    """Test exploration graph: goals, intents, observations, defects, hints, edges, anchors."""

    def __init__(self, store: Store):
        self.store = store

    def goals(self, task_id: int) -> list[dict[str, Any]]:
        return self.store.query("SELECT * FROM goals WHERE task_id=? ORDER BY id", (task_id,))

    async def add_goal(self, task_id: int, text: str) -> int:
        return await self.store.execute(
            "INSERT INTO goals(task_id, text, status) VALUES(?,?,'pending')", (task_id, text)
        )

    async def prove_goal(self, task_id: int, goal_id: int, evidence_ids: list[int]) -> bool:
        """Code-enforced evidence gate for proving a goal (design §6.2)."""
        goal = self.store.one("SELECT * FROM goals WHERE id=? AND task_id=?", (goal_id, task_id))
        if not goal:
            return False
        # Explicit permission/quantified conditions are checked by planner code before calling.
        for eid in evidence_ids:
            node = self.store.one(
                "SELECT n.* FROM nodes n JOIN bindings b ON b.target_id=n.id"
                " WHERE b.task_id=? AND b.target_kind='node' AND b.evidence_id=?"
                " AND b.quote_verified=1 AND n.task_id=? AND n.kind='observation'"
                " AND n.status='confirmed' AND n.confidence='observed' AND n.source!='inference'",
                (task_id, eid, task_id),
            )
            if node:
                await self.store.execute(
                    "UPDATE goals SET status='achieved', evidence_ids=? WHERE id=?",
                    (self.store._j(evidence_ids), goal_id),
                )
                return True
        return False

    def nodes(self, task_id: int, kind: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM nodes WHERE task_id=?"
        params: list[Any] = [task_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        rows = self.store.query(sql + " ORDER BY id", tuple(params))
        for row in rows:
            row["meta"] = self.store._u(row["meta"], {})
        return rows

    def node(self, node_id: int) -> dict[str, Any] | None:
        row = self.store.one("SELECT * FROM nodes WHERE id=?", (node_id,))
        if row:
            row["meta"] = self.store._u(row["meta"], {})
        return row

    async def add_node(
        self, task_id: int, kind: str, summary: str, detail: str = "",
        status: str = "active", confidence: str | None = None,
        source: str | None = None, meta: dict[str, Any] | None = None,
        anchors: dict[str, Any] | None = None,
    ) -> int:
        nid = await self.store.execute(
            "INSERT INTO nodes(task_id, kind, status, summary, detail, confidence, source, meta, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (task_id, kind, status, summary, detail, confidence, source,
             self.store._j(meta or {}), time.time()),
        )
        anchors = anchors or {}
        await self.store.execute(
            "INSERT INTO anchors(task_id, node_id, screen_id, element_id, feature_id)"
            " VALUES(?,?,?,?,?)",
            (task_id, nid, anchors.get("screen_id"), anchors.get("element_id"),
             anchors.get("feature_id")),
        )
        return int(nid)

    async def add_edge(self, task_id: int, kind: str, from_node: int, to_node: int) -> int:
        return await self.store.execute(
            "INSERT INTO edges(task_id, kind, from_node, to_node) VALUES(?,?,?,?)",
            (task_id, kind, from_node, to_node),
        )

    def edges(self, task_id: int) -> list[dict[str, Any]]:
        return self.store.query("SELECT * FROM edges WHERE task_id=? ORDER BY id", (task_id,))

    def root_node(self, task_id: int) -> dict[str, Any] | None:
        return self.store.one(
            "SELECT * FROM nodes WHERE task_id=? AND kind='root' ORDER BY id LIMIT 1", (task_id,)
        )

    async def record_observation(
        self, task_id: int, intent_id: int, summary: str, detail: str,
        evidence_ids: list[int], confidence: Confidence = Confidence.OBSERVED,
        source: ObservationSource = ObservationSource.UI_OBSERVATION,
        anchors: dict[str, Any] | None = None,
    ) -> int:
        """Write back an observation; requires at least one evidence binding."""
        if not evidence_ids:
            raise ValueError("observation requires at least one evidence reference")
        nid = await self.add_node(
            task_id, "observation", summary, detail,
            status=str(ObservationStatus.CONFIRMED), confidence=str(confidence),
            source=str(source), meta={"intent_id": intent_id}, anchors=anchors,
        )
        await self.add_edge(task_id, "produced", intent_id, nid)
        return nid

    def bindings(self, task_id: int, target_kind: str, target_id: int) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT b.*, e.kind AS evidence_kind, e.content AS evidence_content, e.hash"
            " FROM bindings b JOIN evidence e ON e.id=b.evidence_id"
            " WHERE b.task_id=? AND b.target_kind=? AND b.target_id=?",
            (task_id, target_kind, target_id),
        )

    async def bind_evidence(
        self, task_id: int, target_kind: str, target_id: int,
        evidence_id: int, role: EvidenceRole, quote: str = "",
    ) -> bool:
        """Bind evidence and require the quote to appear verbatim in its content (L2)."""
        ev = self.store.one("SELECT * FROM evidence WHERE id=? AND task_id=?", (evidence_id, task_id))
        if not ev:
            return False
        verified = 1 if (not quote or quote in (ev["content"] or "")) else 0
        await self.store.execute(
            "INSERT INTO bindings(task_id, target_kind, target_id, evidence_id, role, quote,"
            " quote_verified) VALUES(?,?,?,?,?,?,?)",
            (task_id, target_kind, target_id, evidence_id, str(role), quote, verified),
        )
        return bool(verified)

    def evidence_level(self, task_id: int, target_kind: str, target_id: int, replayed: bool = False) -> str:
        bs = self.bindings(task_id, target_kind, target_id)
        if not bs:
            return "L0"
        if not all(b["quote_verified"] for b in bs):
            return "L1"
        if replayed:
            return "L3"
        return "L2"
