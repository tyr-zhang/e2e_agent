"""Browser layer for exploration: context per role, login via storageState,
network-layer danger interception (design §6.1 second line), and the
invariant collector wiring (§4.1).

Credentials never enter any model context: tools only know role names, the
passwords are read from env at this layer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

from ..config import Target
from ..invariants import InvariantCollector
from ..safety.danger import DangerEngine
from ..schemas import BlockedAction


class ExploreBrowser:
    def __init__(self, target: Target, danger: DangerEngine,
                 snapshots_dir: Path | None = None):
        self.target = target
        self.danger = danger
        self.snapshots_dir = snapshots_dir
        self._pw = None
        self._browser: Browser | None = None
        self._contexts: dict[str, BrowserContext] = {}
        self.blocked_requests: list[BlockedAction] = []
        self.collectors: list[InvariantCollector] = []

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True)

    async def stop(self) -> None:
        for ctx in self._contexts.values():
            try:
                await ctx.close()
            except Exception:
                pass
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()

    async def __aenter__(self) -> ExploreBrowser:
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.stop()

    # ---- contexts & login (§6.2) ----------------------------------------

    async def context_for(self, role: str) -> BrowserContext:
        if role in self._contexts:
            return self._contexts[role]
        ctx = await self._browser.new_context()
        await self._arm_network_guard(ctx)
        page = await ctx.new_page()
        await self._login(page, role)
        self._contexts[role] = ctx
        return ctx

    async def page_for(self, role: str) -> Page:
        ctx = await self.context_for(role)
        pages = ctx.pages
        return pages[-1] if pages else await ctx.new_page()

    async def _login(self, page: Page, role: str) -> None:
        """Login once per role; storageState semantics live at the context
        level here (a context IS the persisted session for exploration)."""
        rt = self.target.role(role)
        if rt is None:
            return
        await page.goto(self.target.base_url + "/login")
        await page.get_by_test_id("username").fill(rt.username)
        await page.get_by_test_id("password").fill(rt.password())
        await page.get_by_test_id("login-submit").click()
        try:
            await page.wait_for_url("**" + rt.landing, timeout=8000)
        except Exception:
            pass  # login failure surfaces as findings later

    async def relogin_if_kicked(self, page: Page, role: str) -> None:
        if "/login" in page.url and page.url != self.target.base_url + "/login":
            await self._login(page, role)

    # ---- network guard (§6.1 line 2) -------------------------------------

    async def _arm_network_guard(self, ctx: BrowserContext) -> None:
        """Exploration: red requests are aborted and recorded. Nothing is ever
        answered with a fabricated success."""
        async def handler(route):
            request = route.request
            level, rule = self.danger.check_request(request.method, request.url)
            if level == "red":
                self.blocked_requests.append(BlockedAction(
                    url=request.url, kind="request",
                    element_name="", selector="",
                    matched_rule=f"network:{rule}",
                ))
                await route.abort("blockedbyclient")
            else:
                await route.continue_()

        await ctx.route("**/*", handler)

    # ---- per-page collectors ----------------------------------------------

    def attach_collector(self, page: Page, node_id: str | None = None) -> InvariantCollector:
        from ..config import InvariantConfig

        collector = InvariantCollector(InvariantConfig(), node_id=node_id)
        collector.attach(page)
        self.collectors.append(collector)
        return collector

    async def snapshot(self, page: Page, name: str) -> str | None:
        if not self.snapshots_dir:
            return None
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        path = self.snapshots_dir / f"{name}.png"
        try:
            await page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception:
            return None


async def wait_stable(page: Page, timeout: float = 3.0) -> None:
    try:
        await page.wait_for_load_state("networkidle", timeout=int(timeout * 1000))
    except Exception:
        pass
    await asyncio.sleep(0.2)
