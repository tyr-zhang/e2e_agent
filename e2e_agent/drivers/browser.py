"""Playwright browser driver (design §7.3).

Only place that touches Playwright. Produces a normalized UISnapshot using
aria_snapshot() as primary perception with DOM outline fallback, and captures
network/console/page errors continuously.
"""

from __future__ import annotations

import asyncio
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page, async_playwright

from ..models import Action, ActionResult, DangerLevel, Platform, UINode, UISnapshot
from ..oracles import InvariantEngine

DOM_OUTLINE_JS = """
() => {
  const SEL = 'a, button, input, select, textarea, [role], [onclick], form, [data-testid]';
  const visible = el => {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const nameOf = el => {
    const aria = el.getAttribute('aria-label');
    if (aria) return aria;
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const n = document.getElementById(lb); if (n && n.textContent.trim()) return n.textContent.trim(); }
    if (['INPUT','SELECT','TEXTAREA'].includes(el.tagName)) {
      const l = el.id ? document.querySelector('label[for="' + el.id + '"]') : el.closest('label');
      if (l && l.textContent.trim()) return l.textContent.trim();
      return el.getAttribute('placeholder') || '';
    }
    return (el.innerText || '').trim().slice(0, 120);
  };
  const roleOf = el => {
    const e = el.getAttribute('role');
    if (e) return e;
    const t = el.tagName.toLowerCase();
    const m = {a:'link',button:'button',input:'textbox',select:'combobox',textarea:'textbox',
               form:'form',table:'table',ul:'list',ol:'list',li:'listitem',h1:'heading',h2:'heading',h3:'heading'};
    if (t === 'input') {
      const ty = (el.getAttribute('type') || 'text').toLowerCase();
      if (ty === 'checkbox') return 'checkbox';
      if (ty === 'radio') return 'radio';
      if (ty === 'button' || ty === 'submit') return 'button';
    }
    return m[t] || 'generic';
  };
  const out = [];
  document.querySelectorAll(SEL).forEach((el, i) => {
    if (!visible(el)) return;
    const r = el.getBoundingClientRect();
    const testid = el.getAttribute('data-testid') || el.getAttribute('data-test') || null;
    out.push({
      ref: 'e' + i, tag: el.tagName.toLowerCase(), role: roleOf(el), name: nameOf(el),
      stable_id: testid || el.id || null, testid,
      value: el.value != null ? String(el.value) : '',
      editable: ['INPUT','TEXTAREA','SELECT'].includes(el.tagName) || el.isContentEditable,
      enabled: !el.disabled,
      bounds: {x: r.x, y: r.y, width: r.width, height: r.height},
      danger: el.getAttribute('data-e2e-danger') || 'green',
      locator_chain: testid ? ['testid=' + testid] : [
        'role=' + roleOf(el) + (nameOf(el) ? '/name=' + nameOf(el) : ''),
        'text=' + (el.innerText || '').trim().slice(0, 80),
      ],
      form_info: {required: el.hasAttribute('required'), type: el.getAttribute('type') || null},
    });
  });
  return {url: location.href, title: document.title, text: (document.body.innerText || '').slice(0, 6000),
          elements: out};
}
"""


class BrowserDriver:
    def __init__(
        self, base_url: str, role: str = "customer",
        roles: dict[str, Any] | None = None,
        scope: list[str] | None = None,
        network_blocker=None,
        invariants: InvariantEngine | None = None,
        headless: bool = True,
    ):
        self.base_url = base_url.rstrip("/")
        self.role = role
        self.roles = roles or {}
        self.scope = scope or [base_url]
        self.network_blocker = network_blocker
        self.invariants = invariants or InvariantEngine()
        self.headless = headless
        self._pw = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._base_tree: UINode | None = None
        self._network: list[dict[str, Any]] = []
        self._logs: list[dict[str, Any]] = []

    async def open_session(self, spec: dict[str, Any]) -> None:
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=self.headless)
        self._context = await self._browser.new_context()
        if self.network_blocker:
            async def route_handler(route):
                req = route.request
                level, rule = self.network_blocker(req.method, req.url)
                if level == "red":
                    self._network.append({"method": req.method, "url": req.url,
                                          "status": 0, "blocked": True, "rule": rule})
                    await route.abort("blockedbyclient")
                else:
                    await route.continue_()
            await self._context.route("**/*", route_handler)
        self._page = await self._context.new_page()
        self._page.on("response", self._on_response)
        self._page.on("console", self._on_console)
        self._page.on("pageerror", self._on_pageerror)
        await self._login()
        await self.goto(self.base_url)

    async def _login(self) -> None:
        creds = self.roles.get(self.role)
        if not creds:
            return
        await self._page.goto(self.base_url + "/login")
        await self._page.get_by_test_id("username").fill(creds.get("username", self.role))
        await self._page.get_by_test_id("password").fill(creds.get("password", ""))
        await self._page.get_by_test_id("login-submit").click()
        try:
            await self._page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass

    def _on_response(self, resp) -> None:
        self.invariants.on_response(resp)
        if len(self._network) > 500:
            self._network = self._network[-500:]

    def _on_console(self, msg) -> None:
        self.invariants.on_console(msg)
        if len(self._logs) > 500:
            self._logs = self._logs[-500:]

    def _on_pageerror(self, err) -> None:
        self.invariants.on_page_error(err)

    async def goto(self, entry: str) -> None:
        assert self._page is not None
        await self._page.goto(entry, wait_until="domcontentloaded")
        await asyncio.sleep(0.15)

    async def observe(self, mode: str = "delta") -> UISnapshot:
        assert self._page is not None
        outline = await self._page.evaluate(DOM_OUTLINE_JS)
        elements = outline.get("elements", [])
        self._elements_cache = elements
        net, logs = self.invariants.drain_events()
        self._network.extend(net)
        self._logs.extend(logs)
        if len(self._network) > 500:
            self._network = self._network[-500:]
        if len(self._logs) > 500:
            self._logs = self._logs[-500:]
        root = UINode(ref="root", role="root", children=[
            UINode(
                ref=e.get("ref", f"e{i}"), role=e.get("role", "generic"),
                name=e.get("name", ""), stable_id=e.get("stable_id") or "",
                value=e.get("value", ""), bounds=e.get("bounds", {}),
                editable=bool(e.get("editable")), enabled=bool(e.get("enabled", True)),
                danger=DangerLevel(e.get("danger") or "green"),
                locator_chain=e.get("locator_chain", []),
            )
            for i, e in enumerate(elements)
        ])
        tree_dict = root.to_dict()
        snap = UISnapshot(
            platform=Platform.WEB, route=self._page.url, tree=root,
            elements=elements, raw_text=outline.get("text", ""), url=self._page.url,
            network=list(self._network), logs=list(self._logs),
        )
        if mode == "delta" and self._base_tree is not None:
            snap.diff = self._diff(self._base_tree, tree_dict)
        self._base_tree = tree_dict
        return snap

    @staticmethod
    def _diff(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
        def flat(node: dict[str, Any], out: dict[str, dict[str, Any]]) -> None:
            out[node["ref"]] = {k: v for k, v in node.items() if k != "children"}
            for c in node.get("children", []):
                flat(c, out)
        a, b = {}, {}
        flat(old, a)
        flat(new, b)
        return {
            "added": sorted(set(b) - set(a)),
            "removed": sorted(set(a) - set(b)),
            "changed": sorted(k for k in set(a) & set(b) if a[k] != b[k]),
        }

    async def screenshot(self) -> bytes:
        assert self._page is not None
        return await self._page.screenshot(full_page=True)

    async def network(self) -> list[dict[str, Any]]:
        return list(self._network)

    async def logs(self) -> list[dict[str, Any]]:
        return list(self._logs)

    async def reset(self) -> None:
        await self.goto(self.base_url)

    async def close(self) -> None:
        if self._context:
            await self._context.close()
        if self._browser:
            await self._browser.close()
        if self._pw:
            await self._pw.stop()

    def locator_for(self, ref: str):
        """Resolve an element ref to a Playwright locator using the identity chain."""
        assert self._page is not None
        for e in self._last_elements:
            if e.get("ref") == ref:
                chain = e.get("locator_chain", [])
                if chain and chain[0].startswith("testid="):
                    return self._page.get_by_test_id(chain[0].split("=", 1)[1])
                if chain and chain[0].startswith("role="):
                    rest = chain[0][5:]
                    role, _, name = rest.partition("/name=")
                    loc = self._page.get_by_role(role, name=name) if name else self._page.locator(f"[{role}]")
                    return loc.first
                return self._page.locator(f"[data-testid='{ref}']")
        raise KeyError(f"unknown element ref {ref}")

    @property
    def _last_elements(self) -> list[dict[str, Any]]:
        return self.__dict__.get("_elements_cache", [])

    async def act(self, action: Action) -> ActionResult:
        assert self._page is not None
        try:
            kind = action.kind
            if kind == "navigate":
                await self.goto(action.target)
            elif kind == "goto_screen":
                await self.goto(action.target)
            elif kind == "tap":
                await self.locator_for(action.element_ref).click(timeout=5000)
            elif kind == "fill":
                await self.locator_for(action.element_ref).fill(action.value, timeout=5000)
            elif kind == "select":
                await self.locator_for(action.element_ref).select_option(action.value, timeout=5000)
            elif kind == "press_key":
                await self._page.keyboard.press(action.target or action.value)
            elif kind == "scroll":
                await self._page.mouse.wheel(0, float(action.value or 400))
            elif kind == "back":
                await self._page.go_back()
            elif kind == "upload":
                await self.locator_for(action.element_ref).set_input_files(action.value)
            elif kind == "gesture":
                await self._page.mouse.move(100, 100)
                await self._page.mouse.down()
                await self._page.mouse.move(100, 300, steps=5)
                await self._page.mouse.up()
            else:
                return ActionResult(ok=False, detail=f"unsupported action {kind}")
            await asyncio.sleep(0.1)
            return ActionResult(ok=True, detail=kind)
        except Exception as exc:
            return ActionResult(ok=False, detail=f"{type(exc).__name__}: {exc}")
