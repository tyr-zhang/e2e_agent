"""The network-layer danger guard (design §6.1 line 2) — verified against a
real browser + the demo app: red requests are aborted and logged even when
text matching would never see them."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("WEBPROBE_DEMO_CUSTOMER_PASSWORD", "customer123")

from demo_target.serve import DemoServer  # noqa: E402
from webprobe.config import DangerRules, Target  # noqa: E402
from webprobe.explore.browser import ExploreBrowser  # noqa: E402
from webprobe.safety.danger import DangerEngine  # noqa: E402


class _Role:
    def __init__(self, role, pw):
        self.role, self._pw, self.landing, self.username = role, pw, "/", role

    def password(self):
        return self._pw


@pytest.mark.asyncio
async def test_network_guard_aborts_red_requests():
    with DemoServer(flags=set()) as srv:
        target = Target(name="demo", base_url=srv.base_url, roles={
            "customer": _Role("customer", "customer123")}, default_role="customer")
        engine = DangerEngine(DangerRules.load(None))
        async with ExploreBrowser(target, engine) as browser:
            page = await browser.page_for("customer")
            # attempt a red POST from inside the page: the guard must abort it
            result = await page.evaluate(
                """async () => {
                    try {
                        const resp = await fetch('/api/payments', {
                            method: 'POST',
                            headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                            body: 'order_id=1001',
                        });
                        return {status: resp.status};
                    } catch (e) {
                        return {aborted: String(e)};
                    }
                }""")
            assert result.get("aborted"), f"expected abort, got {result}"
            # the abort is recorded as a blocked request
            assert any(b.kind == "request" and "/api/payments" in b.url
                       for b in browser.blocked_requests)
            # non-red requests pass through
            ok = await page.evaluate(
                "async () => { const r = await fetch('/login'); return r.status; }")
            assert ok == 200
