"""Deterministic oracles (design §8.5): invariants and suspicious patterns, zero LLM."""

from __future__ import annotations

import re
from typing import Any

from ..models import UISnapshot

DEFAULT_TEXT_PATTERNS = [
    r"\b(undefined|null|NaN|Infinity)\b",
    r"\[object Object\]",
    r"(Traceback|Exception|SQLSTATE|ECONNREFUSED|Internal Server Error)",
]
NEGATIVE_MONEY_RE = re.compile(r"¥\s*-\d|[￥$]\s*-\d|-\d+\.\d{2}")


class InvariantEngine:
    """Runs after every action; findings are written directly into the graph
    with source=harness_check and verified evidence (L2)."""

    def __init__(self, config: dict[str, Any] | None = None):
        self.config = config or {}
        self.findings: list[dict[str, Any]] = []
        self._pending_network: list[dict[str, Any]] = []
        self._pending_logs: list[dict[str, Any]] = []

    def check(self, snap: UISnapshot) -> list[dict[str, Any]]:
        hits: list[dict[str, Any]] = []
        cfg = self.config

        if cfg.get("console_errors", True):
            for log in snap.logs:
                if log.get("level") == "error" and not self._ignored(log.get("text", "")):
                    hits.append({"type": "console_errors", "severity": "high",
                                 "detail": log.get("text", "")[:300]})
        if cfg.get("http_5xx", True):
            for net in snap.network:
                if net.get("status", 0) >= 500:
                    hits.append({"type": "http_5xx", "severity": "critical",
                                 "detail": f"{net.get('method')} {net.get('url')} -> {net.get('status')}"})
        if cfg.get("http_4xx_unexpected", True):
            allow = set(cfg.get("allow_4xx", [401, 404]))
            for net in snap.network:
                st = net.get("status", 0)
                if 400 <= st < 500 and st not in allow:
                    hits.append({"type": "http_4xx_unexpected", "severity": "medium",
                                 "detail": f"{net.get('method')} {net.get('url')} -> {st}"})
        text = snap.raw_text or ""
        if cfg.get("suspicious_text", True):
            for pat in DEFAULT_TEXT_PATTERNS:
                m = re.search(pat, text)
                if m:
                    hits.append({"type": "suspicious_text", "severity": "medium",
                                 "detail": f"matched {pat}: {m.group(0)}"})
        if cfg.get("negative_money", True):
            for m in NEGATIVE_MONEY_RE.finditer(text):
                hits.append({"type": "negative_money", "severity": "high",
                             "detail": f"negative amount displayed: {m.group(0)}"})
        # de-duplicate within a step
        seen = set()
        unique = []
        for h in hits:
            key = (h["type"], h["detail"])
            if key not in seen:
                seen.add(key)
                unique.append(h)
        self.findings.extend(unique)
        return unique

    def on_response(self, resp: Any) -> None:
        """Store response metadata for the next check(); no event-loop I/O."""
        try:
            self._pending_network.append({
                "method": resp.request.method, "url": resp.url, "status": resp.status,
            })
        except Exception:
            pass

    def on_console(self, msg: Any) -> None:
        try:
            self._pending_logs.append({"level": msg.type, "text": msg.text or ""})
        except Exception:
            pass

    def on_page_error(self, err: Any) -> None:
        self._pending_logs.append({"level": "pageerror", "text": str(err)})

    def drain_events(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        net, logs = self._pending_network, self._pending_logs
        self._pending_network, self._pending_logs = [], []
        return list(net), list(logs)

    def _ignored(self, text: str) -> bool:
        return any(p in text for p in self.config.get("ignore_console", ["ResizeObserver loop"]))

    def drain(self) -> list[dict[str, Any]]:
        out = list(self.findings)
        self.findings.clear()
        return out
