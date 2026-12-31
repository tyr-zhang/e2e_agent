"""Invariant collection (design §4.1 ②, §5.4) — free assertions, zero LLM.

One collector instance attaches to a Playwright page (works with both the
sync and async APIs — handlers only touch sync properties) and records
violations of the configured invariants. Used:
  - during exploration, per node (findings land in the AppModel)
  - during execution, as an autouse pytest fixture that fails the test when
    the app under it violated invariants, even if the test's own assertions
    all passed.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from ..config import InvariantConfig
from ..schemas import Finding


class InvariantCollector:
    def __init__(self, config: InvariantConfig, node_id: str | None = None,
                 url: str | None = None):
        self.config = config
        self.node_id = node_id
        self.url = url
        self.findings: list[Finding] = []
        self._page: Any = None
        self._request_times: dict[Any, float] = {}
        self._on_finding: list[Callable[[Finding], None]] = []

    # ---- wiring --------------------------------------------------------

    def attach(self, page: Any) -> None:
        """Attach listeners to a Playwright page (sync or async API).

        The collector tracks the page's current URL so findings can be
        attributed to the right node even when the page navigates during
        exploration."""
        self._page = page
        page.on("console", self.on_console)
        page.on("pageerror", self.on_page_error)
        page.on("request", self._on_request)
        page.on("response", self.on_response)

    def _url_now(self) -> str | None:
        try:
            return self._page.url if self._page is not None else self.url
        except Exception:
            return self.url

    def on_finding(self, callback: Callable[[Finding], None]) -> None:
        self._on_finding.append(callback)

    def _emit(self, finding: Finding) -> None:
        self.findings.append(finding)
        for cb in self._on_finding:
            cb(finding)

    # ---- handlers (sync-only properties; valid in both playwright APIs) -

    def on_console(self, msg: Any) -> None:
        if msg.type != "error":
            return
        cfg = self.config.entries.get("console_errors", {})
        if not cfg.get("enabled", True):
            return
        text = msg.text or ""
        for pattern in cfg.get("ignore", []) or []:
            if pattern in text:
                return
        self._emit(Finding(
            type="console_errors", severity=cfg.get("severity", "high"),
            node_id=self.node_id, url=self._url_now(), detail=text[:300],
            evidence=f"console.error: {text[:300]}",
        ))

    def on_page_error(self, err: Any) -> None:
        cfg = self.config.entries.get("unhandled_rejection", {})
        if not cfg.get("enabled", True):
            return
        text = str(err)
        for pattern in cfg.get("ignore", []) or []:
            if pattern in text:
                return
        self._emit(Finding(
            type="unhandled_rejection", severity=cfg.get("severity", "high"),
            node_id=self.node_id, url=self._url_now(), detail=text[:300],
            evidence=f"unhandled rejection: {text[:300]}",
        ))

    def _on_request(self, request: Any) -> None:
        self._request_times[request] = time.monotonic()

    def on_response(self, response: Any) -> None:
        status = response.status
        url = response.url
        cfg5 = self.config.entries.get("http_5xx", {})
        if cfg5.get("enabled", True) and status >= 500:
            self._emit(Finding(
                type="http_5xx", severity=cfg5.get("severity", "critical"),
                node_id=self.node_id, url=url, detail=f"HTTP {status}",
                evidence=f"{response.request.method} {url} -> {status}",
            ))
            return
        cfg4 = self.config.entries.get("http_4xx_unexpected", {})
        if cfg4.get("enabled", True) and 400 <= status < 500:
            if status not in (cfg4.get("allow", []) or []):
                self._emit(Finding(
                    type="http_4xx_unexpected", severity=cfg4.get("severity", "medium"),
                    node_id=self.node_id, url=url, detail=f"HTTP {status}",
                    evidence=f"{response.request.method} {url} -> {status}",
                ))
        # response time
        cfg_rt = self.config.entries.get("response_time", {})
        if cfg_rt.get("enabled", True):
            start = self._request_times.pop(response.request, None)
            if start is not None:
                elapsed_ms = (time.monotonic() - start) * 1000
                threshold = cfg_rt.get("threshold_ms", 3000)
                if elapsed_ms > threshold:
                    self._emit(Finding(
                        type="response_time", severity=cfg_rt.get("severity", "low"),
                        node_id=self.node_id, url=url,
                        detail=f"{elapsed_ms:.0f}ms > {threshold}ms",
                        evidence=f"{response.request.method} {url} took {elapsed_ms:.0f}ms",
                    ))
        else:
            self._request_times.pop(response.request, None)

    # ---- explicit (non-event) invariants --------------------------------

    def note_form_bypass(self, detail: str) -> None:
        cfg = self.config.entries.get("form_validation", {})
        if not cfg.get("enabled", True):
            return
        self._emit(Finding(
            type="form_validation", severity=cfg.get("severity", "high"),
            node_id=self.node_id, url=self.url, detail=detail,
            evidence=detail,
        ))

    def note_custom(self, finding: Finding) -> None:
        self._emit(finding)

    # ---- results --------------------------------------------------------

    def violations(self) -> list[Finding]:
        """Findings for enabled invariants (custom/pattern findings pass through)."""
        return list(self.findings)

    def assert_clean(self) -> list[Finding]:
        """Violation list for the caller to act on (pytest fixture fails the
        test when non-empty; exploration stores them on the node)."""
        return self.violations()

    def summary(self) -> str:
        if not self.findings:
            return "clean"
        by_type: dict[str, int] = {}
        for f in self.findings:
            by_type[f.type] = by_type.get(f.type, 0) + 1
        return ", ".join(f"{k}x{v}" for k, v in sorted(by_type.items()))
