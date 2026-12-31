"""SQLite (WAL) storage with a single serialized writer and a PostgreSQL-migratable schema."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    platform TEXT NOT NULL,
    env_level TEXT NOT NULL,
    entry TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '[]',
    roles TEXT NOT NULL DEFAULT '{}',
    config TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS features (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL REFERENCES targets(id),
    name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',
    UNIQUE(target_id, name)
);
CREATE TABLE IF NOT EXISTS screens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id INTEGER NOT NULL REFERENCES targets(id),
    fingerprint TEXT NOT NULL,
    route_template TEXT NOT NULL,
    skeleton TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 1,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    UNIQUE(target_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS elements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    screen_id INTEGER NOT NULL REFERENCES screens(id),
    element_key TEXT NOT NULL,
    role TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    stable_id TEXT NOT NULL DEFAULT '',
    stability TEXT NOT NULL DEFAULT 'medium',
    danger TEXT NOT NULL DEFAULT 'green',
    locator_chain TEXT NOT NULL DEFAULT '[]',
    form_info TEXT NOT NULL DEFAULT '{}',
    UNIQUE(screen_id, element_key)
);
CREATE TABLE IF NOT EXISTS transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_screen INTEGER NOT NULL REFERENCES screens(id),
    to_screen INTEGER NOT NULL REFERENCES screens(id),
    action_kind TEXT NOT NULL,
    element_key TEXT NOT NULL DEFAULT '',
    UNIQUE(from_screen, to_screen, action_kind, element_key)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    target_id INTEGER NOT NULL REFERENCES targets(id),
    role TEXT NOT NULL DEFAULT 'customer',
    constraints TEXT NOT NULL DEFAULT '[]',
    budget TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'running',
    coverage_complete INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    evidence_ids TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS constraints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    summary TEXT NOT NULL,
    type TEXT NOT NULL,
    dimension TEXT NOT NULL,
    platform TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'customer',
    anchors TEXT NOT NULL DEFAULT '{}',
    requirements TEXT NOT NULL DEFAULT '[]',
    side_effects TEXT NOT NULL DEFAULT 'read',
    data TEXT NOT NULL DEFAULT '{}',
    parent_ids TEXT NOT NULL DEFAULT '[]',
    priority INTEGER NOT NULL DEFAULT 5,
    status TEXT NOT NULL DEFAULT 'open',
    claim_token TEXT,
    claimed_by TEXT,
    lease_until REAL NOT NULL DEFAULT 0,
    heartbeat_at REAL NOT NULL DEFAULT 0,
    stop_reason TEXT,
    conversation TEXT NOT NULL DEFAULT '[]',
    steps_done INTEGER NOT NULL DEFAULT 0,
    turns_done INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    confidence TEXT,
    source TEXT,
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    from_node INTEGER NOT NULL,
    to_node INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS anchors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    node_id INTEGER NOT NULL REFERENCES nodes(id),
    screen_id INTEGER REFERENCES screens(id),
    element_id INTEGER REFERENCES elements(id),
    feature_id INTEGER REFERENCES features(id)
);

CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    hash TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    intent_id INTEGER REFERENCES intents(id),
    idx INTEGER NOT NULL,
    action TEXT NOT NULL,
    before_screen TEXT,
    after_screen TEXT,
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    gate_decision TEXT NOT NULL DEFAULT 'allow',
    gate_rule TEXT NOT NULL DEFAULT '',
    time REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    target_kind TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    evidence_id INTEGER NOT NULL REFERENCES evidence(id),
    role TEXT NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    quote_verified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS defects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    title TEXT NOT NULL,
    severity TEXT NOT NULL,
    basis_type TEXT NOT NULL,
    basis_ref TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    steps TEXT NOT NULL DEFAULT '[]',
    counter_evidence TEXT NOT NULL DEFAULT '',
    confidence_note TEXT NOT NULL DEFAULT '',
    evidence_level TEXT NOT NULL DEFAULT 'L0',
    verification_status TEXT NOT NULL DEFAULT 'unverified',
    disposition TEXT NOT NULL DEFAULT 'candidate',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS coverage (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    target_id INTEGER NOT NULL,
    screen_id INTEGER NOT NULL REFERENCES screens(id),
    dimension TEXT NOT NULL,
    result TEXT NOT NULL,
    basis_type TEXT NOT NULL DEFAULT '',
    basis_ref TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (task_id, target_id, screen_id, dimension)
);
CREATE TABLE IF NOT EXISTS coverage_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    target_id INTEGER NOT NULL,
    screen_id INTEGER NOT NULL,
    dimension TEXT NOT NULL,
    result TEXT NOT NULL,
    basis_type TEXT NOT NULL DEFAULT '',
    basis_ref TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    time REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS guard_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    priority INTEGER NOT NULL,
    name TEXT NOT NULL,
    match TEXT NOT NULL,
    decision TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS exemptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    screen_id INTEGER,
    element_id INTEGER,
    env_level TEXT NOT NULL,
    reason TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    intent_id INTEGER REFERENCES intents(id),
    step_idx INTEGER NOT NULL,
    action TEXT NOT NULL,
    screen_id TEXT NOT NULL DEFAULT '',
    element_ref TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL,
    risk_score INTEGER NOT NULL DEFAULT 0,
    risk_level TEXT NOT NULL DEFAULT 'low',
    status TEXT NOT NULL DEFAULT 'pending',
    decision_source TEXT,
    decided_by TEXT,
    decide_reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    decided_at REAL
);
CREATE TABLE IF NOT EXISTS scope_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    pattern TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    base_url TEXT NOT NULL,
    api_key_env TEXT NOT NULL DEFAULT 'OPENAI_API_KEY',
    model TEXT NOT NULL,
    context_window INTEGER NOT NULL DEFAULT 128000,
    capabilities TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS task_profiles (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    profile_name TEXT NOT NULL,
    ord INTEGER NOT NULL,
    PRIMARY KEY (task_id, profile_name)
);
CREATE TABLE IF NOT EXISTS profile_health (
    name TEXT NOT NULL PRIMARY KEY,
    circuit_open_until REAL NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    intent_id INTEGER REFERENCES intents(id),
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    profile TEXT NOT NULL,
    latency REAL NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    time REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    time REAL NOT NULL
);

-- P1: lessons, templates, inheritance, skills and MCP (§12)
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product TEXT NOT NULL DEFAULT '',
    feature TEXT NOT NULL DEFAULT '',
    trigger TEXT NOT NULL,
    action TEXT NOT NULL,
    kind TEXT NOT NULL,
    inject_mode TEXT NOT NULL DEFAULT 'record_only',
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS lesson_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lesson_id INTEGER NOT NULL REFERENCES lessons(id),
    evidence_type TEXT NOT NULL,
    evidence_id INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS lesson_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lesson_id INTEGER NOT NULL REFERENCES lessons(id),
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    outcome TEXT NOT NULL DEFAULT '',
    time REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    dimensions TEXT NOT NULL DEFAULT '[]',
    budget TEXT NOT NULL DEFAULT '{}',
    constraints TEXT NOT NULL DEFAULT '[]',
    guard_rules TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS task_inheritance (
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    source_task_id INTEGER NOT NULL REFERENCES tasks(id),
    ord INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, source_task_id)
);
CREATE TABLE IF NOT EXISTS skills (
    name TEXT NOT NULL PRIMARY KEY,
    description TEXT NOT NULL,
    path TEXT NOT NULL,
    required_mcp TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS mcp_services (
    name TEXT NOT NULL PRIMARY KEY,
    description TEXT NOT NULL,
    command TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 0
);
"""


class Store:
    """Thread-safe SQLite store; all writes go through a serialized asyncio lock."""

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()
        self._lock = asyncio.Lock()

    def close(self) -> None:
        self._db.close()

    @staticmethod
    def _j(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _u(raw: str | None, default: Any = None) -> Any:
        if raw is None or raw == "":
            return default
        return json.loads(raw)

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        row = self._db.execute(sql, params).fetchone()
        return dict(row) if row else None

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        async with self._lock:
            cur = self._db.execute(sql, params)
            self._db.commit()
            return cur.lastrowid or 0

    async def execute_cond(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """Conditional update: returns rowcount for fencing/atomic claim."""
        async with self._lock:
            cur = self._db.execute(sql, params)
            self._db.commit()
            return cur.rowcount

    async def batch(self, statements: list[tuple[str, tuple[Any, ...]]]) -> list[int]:
        async with self._lock:
            ids = []
            for sql, params in statements:
                cur = self._db.execute(sql, params)
                ids.append(cur.lastrowid or 0)
            self._db.commit()
            return ids

    async def activity(self, task_id: int, kind: str, payload: dict[str, Any] | None = None) -> None:
        await self.execute(
            "INSERT INTO activity(task_id, kind, payload, time) VALUES(?,?,?,?)",
            (task_id, kind, self._j(payload or {}), time.time()),
        )
