"""Model-agnostic Provider pool with OpenAI-compatible backend, failover,
circuit breaking and per-call metering (design §13)."""

from __future__ import annotations

import os
import time
from typing import Any

from ..storage import Store

PROFILE_DEFAULTS = [
    {"name": "default", "base_url": "https://api.openai.com/v1",
     "api_key_env": "OPENAI_API_KEY", "model": "gpt-4o-mini",
     "context_window": 128000, "capabilities": {"mid_turn_system": False}},
]


class Provider:
    def __init__(self, profile: dict[str, Any], store: Store):
        self.profile = profile
        self.store = store
        self.name = profile["name"]
        self.base_url = profile["base_url"]
        self.model = profile["model"]
        self.api_key_env = profile.get("api_key_env", "OPENAI_API_KEY")
        self._client = None

    def available(self) -> bool:
        if self.name == "heuristic":
            return True
        return bool(os.environ.get(self.api_key_env))

    def circuit_open(self) -> bool:
        row = self.store.one("SELECT circuit_open_until FROM profile_health WHERE name=?", (self.name,))
        return bool(row and row["circuit_open_until"] > time.time())

    def record_failure(self, hard: bool = False) -> None:
        row = self.store.one("SELECT * FROM profile_health WHERE name=?", (self.name,))
        fails = int(row["consecutive_failures"]) + 1 if row else 1
        cooldown = 300.0 if hard else (60.0 * min(fails, 5))
        until = time.time() + cooldown if (hard or fails >= 3) else 0.0
        self.store._db.execute(
            "INSERT INTO profile_health(name, circuit_open_until, consecutive_failures)"
            " VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET"
            " circuit_open_until=excluded.circuit_open_until,"
            " consecutive_failures=excluded.consecutive_failures",
            (self.name, until, fails),
        )
        self.store._db.commit()

    def record_success(self) -> None:
        self.store._db.execute(
            "UPDATE profile_health SET circuit_open_until=0, consecutive_failures=0 WHERE name=?",
            (self.name,),
        )
        self.store._db.commit()

    async def complete(self, messages: list[dict[str, Any]],
                       tools: list[dict[str, Any]] | None = None,
                       effort: str = "medium") -> dict[str, Any]:
        """Call OpenAI-compatible chat completions; return {content, tool_calls, usage}."""
        if self.name == "heuristic":
            return {"content": "", "tool_calls": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0}}
        from openai import AsyncOpenAI

        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=os.environ.get(self.api_key_env) or "unused",
                base_url=self.base_url,
                timeout=60.0,
                max_retries=0,
            )
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        started = time.monotonic()
        try:
            resp = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:
            hard = any(k in str(exc).lower() for k in ("401", "403", "404", "quota", "not found"))
            self.record_failure(hard=hard)
            raise
        self.record_success()
        msg = resp.choices[0].message
        usage = resp.usage
        return {
            "content": msg.content or "",
            "tool_calls": [
                {"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments}
                for tc in (msg.tool_calls or [])
            ],
            "usage": {
                "prompt_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                "completion_tokens": getattr(usage, "completion_tokens", 0) or 0,
            },
            "latency": time.monotonic() - started,
        }


class ProviderPool:
    def __init__(self, store: Store, task_id: int | None = None, chain: list[str] | None = None):
        self.store = store
        self.task_id = task_id
        self.profiles: dict[str, dict[str, Any]] = {}
        for row in store.query("SELECT * FROM profiles"):
            self.profiles[row["name"]] = row
        if "heuristic" not in self.profiles:
            self.profiles["heuristic"] = {
                "name": "heuristic", "base_url": "", "api_key_env": "",
                "model": "heuristic", "context_window": 128000, "capabilities": {},
            }
        names = chain or []
        if not names and task_id is not None:
            names = [r["profile_name"] for r in store.query(
                "SELECT profile_name FROM task_profiles WHERE task_id=? ORDER BY ord", (task_id,))]
        if not names:
            names = ["default", "heuristic"]
        self.chain = [self.profiles[n] for n in names if n in self.profiles]

    async def register_defaults(self, task_id: int) -> None:
        for p in PROFILE_DEFAULTS:
            await self.store.execute(
                "INSERT OR IGNORE INTO profiles(name, base_url, api_key_env, model, context_window,"
                " capabilities) VALUES(?,?,?,?,?,?)",
                (p["name"], p["base_url"], p["api_key_env"], p["model"],
                 p["context_window"], self.store._j(p["capabilities"])),
            )
        await self.store.execute(
            "INSERT OR IGNORE INTO task_profiles(task_id, profile_name, ord) VALUES(?,?,?)",
            (task_id, "default", 0),
        )
        await self.store.execute(
            "INSERT OR IGNORE INTO task_profiles(task_id, profile_name, ord) VALUES(?,?,?)",
            (task_id, "heuristic", 1),
        )

    async def complete(self, role: str, messages: list[dict[str, Any]],
                       tools: list[dict[str, Any]] | None = None,
                       intent_id: int | None = None, effort: str = "medium") -> dict[str, Any]:
        """Try profiles in order; on exhaustion stop — never fall back to global default."""
        last_err: Exception | None = None
        for prof in self.chain:
            provider = Provider(prof, self.store)
            if not provider.available() or provider.circuit_open():
                continue
            try:
                result = await provider.complete(messages, tools, effort)
                if self.task_id is not None:
                    u = result.get("usage", {})
                    await self.store.execute(
                        "INSERT INTO usage(task_id, intent_id, role, model, profile, latency,"
                        " input_tokens, output_tokens, status, time) VALUES(?,?,?,?,?,?,?,?,'ok',?)",
                        (self.task_id, intent_id, role, provider.model, provider.name,
                         result.get("latency", 0.0), u.get("prompt_tokens", 0),
                         u.get("completion_tokens", 0), time.time()),
                    )
                return result
            except Exception as exc:
                last_err = exc
                if "stream" in str(exc).lower():
                    break
                continue
        raise RuntimeError(f"all profiles exhausted: {last_err}")

    def tokens_used(self, task_id: int) -> int:
        row = self.store.one(
            "SELECT SUM(input_tokens + output_tokens) AS total FROM usage WHERE task_id=?", (task_id,)
        )
        return int(row["total"] or 0) if row else 0

    def calls_used(self, task_id: int) -> int:
        row = self.store.one("SELECT COUNT(*) AS c FROM usage WHERE task_id=?", (task_id,))
        return int(row["c"] or 0) if row else 0
