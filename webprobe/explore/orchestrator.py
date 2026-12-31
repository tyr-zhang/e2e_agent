"""Exploration orchestration (design §3.3).

The BFS is owned by CODE — the model never maintains a visited set or crawl
priority. Each popped state gets one independent node_analyst run. The
privilege-matrix pass explores role-gated pages and verifies access control
as the low-priv role (design §4.2 strategy 4).
"""

from __future__ import annotations

import heapq
import json
import time
from collections.abc import Callable
from pathlib import Path

from agents import RunConfig, Runner
from agents.run_config import ToolExecutionConfig

from ..config import ExplorePolicy, Target, WebprobeConfig
from ..explore.agent import BudgetState, ExploreContext, make_node_analyst
from ..explore.browser import ExploreBrowser, wait_stable
from ..explore.fingerprint import fingerprint, skeleton_from_a11y, templatize
from ..explore.perception import get_a11y_tree, get_dom_outline
from ..schemas import AppModel, Finding, NodeModel, node_id_for


async def explore(config: WebprobeConfig, browser: ExploreBrowser,
                  requirements_texts: list[str] | None = None,
                  should_stop: Callable[[], bool] | None = None,
                  on_progress: Callable[[str], None] | None = None) -> AppModel:
    """`should_stop` is polled between pages (a cancelled job keeps the pages
    it already analysed). `on_progress` receives one line per analysed page."""
    target = config.target
    policy = config.explore_policy
    agent = make_node_analyst(config.model)
    budget = BudgetState()
    model = AppModel(explore_run_id=f"explore_{int(time.time())}",
                     generated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    collector = browser.attach_collector(page=await browser.page_for(target.default_role))
    findings_assigned = 0
    login_redirects = 0
    seen: set[str] = set()
    used_ids: set[str] = set()
    frontier: list[tuple[float, int, int, str, str]] = []
    seq = 0

    def push(url: str, depth: int, role: str) -> None:
        nonlocal seq
        priority = _priority(url, depth, seen, requirements_texts or [], policy)
        heapq.heappush(frontier, (-priority, seq, depth, url, role))
        seq += 1

    push(target.base_url + target.role(target.default_role).landing
         if target.role(target.default_role) else target.base_url + "/", 0, target.default_role)

    def stopped() -> bool:
        return bool(should_stop and should_stop())

    while frontier and not stopped() and policy.budget.ok(
            nodes=budget.nodes, actions=budget.actions, seconds=budget.elapsed()):
        _neg, _s, depth, url, role = heapq.heappop(frontier)
        page = await browser.page_for(role)
        await page.goto(url)
        await wait_stable(page)
        await browser.relogin_if_kicked(page, role)
        if "/login" in page.url:
            login_redirects += 1
            continue
        if not policy.allows_path(page.url[len(target.base_url):] if page.url.startswith(target.base_url) else page.url):
            continue
        tree = await get_a11y_tree(page)
        skeleton = skeleton_from_a11y(tree, policy.strip_roles)
        template = templatize(page.url, target.base_url, policy.keep_query_params)
        fp = fingerprint(template, skeleton)
        if fp in seen:
            continue
        seen.add(fp)
        budget.nodes += 1

        node_id = _fresh_id(node_id_for(template), used_ids)
        used_ids.add(node_id)
        ctx = ExploreContext(
            browser=browser, policy=policy, danger=browser.danger, role=role,
            node_id=node_id, url_template=template, sample_url=page.url,
            depth=depth, budget=budget,
        )
        task = json.dumps({
            "node_id": node_id, "url_template": template, "sample_url": page.url,
            "title_hint": await page.title(), "depth": depth, "fingerprint": fp,
            "role": role, "budget_left": {
                "nodes": policy.budget.max_nodes - budget.nodes,
                "actions": policy.budget.max_actions - budget.actions,
            },
        }, ensure_ascii=False)
        try:
            result = await Runner.run(agent, task, context=ctx,
                                      max_turns=policy.budget.max_turns_per_node,
                                      run_config=RunConfig(tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)))
            node: NodeModel = result.final_output
        except Exception as e:  # noqa: BLE001 — budget guard trips etc.
            import os as _os
            import traceback as _tb

            if _os.environ.get("WEBPROBE_DEBUG"):
                _tb.print_exc()
            node = NodeModel(node_id=node_id, url_template=template,
                             sample_url=page.url, title=await page.title(),
                             purpose=f"(分析中止: {e})", fingerprint=fp)
        node.node_id = node_id
        node.url_template = template
        node.sample_url = page.url
        node.fingerprint = fp
        node.invariant_findings = _collect_node_findings(
            collector.findings[findings_assigned:], ctx.findings, template, target)
        findings_assigned = len(collector.findings)
        await browser.snapshot(page, node_id)
        node.snapshot_path = f"snapshots/{node_id}.png"
        model.nodes.append(node)
        if on_progress:
            on_progress(f"已分析第 {len(model.nodes)} 个页面：{template}")

        pushed_templates: set[str] = set()
        for edge in node.outgoing_edges:
            if edge.to_hint in ("#blocked", "") or edge.danger == "red":
                continue
            if edge.to_hint == template or edge.to_hint in pushed_templates:
                continue
            pushed_templates.add(edge.to_hint)
            for entry in ctx.edge_log:
                if entry.get("url_template") == edge.to_hint and entry.get("url"):
                    push(entry["url"], depth + 1, role)

    # ---- privilege matrix pass (§4.2 strategy 4) --------------------------
    for role in target.roles:
        if role == target.default_role or stopped():
            continue
        await _explore_role_gated(config, browser, agent, model, collector,
                                  seen, used_ids, budget, role)

    model.blocked_actions = browser.danger.blocked + browser.blocked_requests
    if budget.nodes == 0 and login_redirects:
        raise RuntimeError(
            f"探索被登录页拦截（{login_redirects} 次重定向到 /login）。"
            "请检查角色的用户名与密码环境变量是否正确。")
    model.stats = {
        "nodes": len(model.nodes),
        "actions": budget.actions,
        "duration_s": round(budget.elapsed(), 1),
        "blocked_actions": len(model.blocked_actions),
        "testid_gaps": sum(len(n.testid_gaps) for n in model.nodes),
        "invariant_findings": sum(len(n.invariant_findings) for n in model.nodes),
        "cancelled": stopped(),
    }
    return model


def _fresh_id(base: str, used: set[str]) -> str:
    if base not in used:
        return base
    n = 2
    while f"{base}_{n}" in used:
        n += 1
    return f"{base}_{n}"


def _priority(url: str, depth: int, seen: set[str], req_texts: list[str],
              policy: ExplorePolicy) -> float:
    w = policy.priority_weights
    template = url
    segments = [s for s in template.split("/") if s and s != ":id"]
    req_hit = sum(1 for t in req_texts for seg in segments if seg and seg in t)
    form_likely = any(k in template for k in ("new", "create", "edit", "checkout",
                                              "login", "form", "add"))
    state_change = any(k in template for k in ("new", "create", "edit", "checkout", "add"))
    similarity = sum(1 for t in seen if t.rsplit("/", 1)[0] == template.rsplit("/", 1)[0])
    return (w.get("requirement_hit", 1.0) * min(req_hit, 3)
            + w.get("form_complexity", 0.6) * (1.0 if form_likely else 0.0)
            + w.get("state_change", 0.8) * (1.0 if state_change else 0.0)
            - w.get("depth", 0.3) * depth
            - w.get("similarity", 0.5) * similarity)


def _collect_node_findings(collector_new: list[Finding], ctx_findings: list[Finding],
                           template: str, target: Target) -> list[Finding]:
    out: list[Finding] = []
    seen_keys: set[tuple] = set()

    def add(finding: Finding) -> None:
        key = (finding.type, finding.detail)
        if key in seen_keys:
            return
        seen_keys.add(key)
        out.append(finding)

    for finding in ctx_findings:
        finding.node_id = finding.node_id or None
        add(finding)
    for finding in collector_new:
        if finding.url and finding.url.startswith(target.base_url):
            ftemplate = templatize(finding.url, target.base_url)
            if ftemplate == template:
                add(finding)
                continue
        # navigation-triggered findings without a URL match attach to this node
        if not finding.url:
            add(finding)
    return out


async def _explore_role_gated(config: WebprobeConfig, browser: ExploreBrowser,
                              agent, model: AppModel, collector, seen: set,
                              used_ids: set, budget: BudgetState, role: str) -> None:
    """Explore pages reachable only by elevated roles, then verify the
    low-priv role is actually denied (privilege leak check)."""
    target = config.target
    policy = config.explore_policy
    admin_page = await browser.page_for(role)
    landing = target.role(role).landing if target.role(role) else "/"
    await admin_page.goto(target.base_url + landing)
    await wait_stable(admin_page)
    outline = await get_dom_outline(admin_page)
    links = [e for e in outline.get("elements", []) if e.get("tag") == "a" and e.get("href")]
    for link in links:
        href = link.get("href")
        if not href or href.startswith("#"):
            continue
        url = href if href.startswith("http") else target.base_url + href
        template = templatize(url, target.base_url)
        if template in {n.url_template for n in model.nodes}:
            continue
        if not policy.allows_path(url[len(target.base_url):] if url.startswith(target.base_url) else url):
            continue
        # analyze as the elevated role
        await admin_page.goto(url)
        await wait_stable(admin_page)
        tree = await get_a11y_tree(admin_page)
        skeleton = skeleton_from_a11y(tree, policy.strip_roles)
        fp = fingerprint(template, skeleton)
        if fp in seen:
            continue
        seen.add(fp)
        node_id = _fresh_id(node_id_for(template), used_ids)
        used_ids.add(node_id)
        ctx = ExploreContext(
            browser=browser, policy=policy, danger=browser.danger, role=role,
            node_id=node_id, url_template=template, sample_url=admin_page.url,
            depth=0, budget=budget, requires_role=[role],
        )
        task = json.dumps({
            "node_id": node_id, "url_template": template,
            "sample_url": admin_page.url, "title_hint": await admin_page.title(),
            "depth": 0, "fingerprint": fp, "role": role,
            "requires_role": [role],
        }, ensure_ascii=False)
        try:
            result = await Runner.run(agent, task, context=ctx,
                                      max_turns=policy.budget.max_turns_per_node,
                                      run_config=RunConfig(tool_execution=ToolExecutionConfig(max_function_tool_concurrency=1)))
            node: NodeModel = result.final_output
        except Exception as e:  # noqa: BLE001 — budget guard trips etc.
            import os as _os
            import traceback as _tb

            if _os.environ.get("WEBPROBE_DEBUG"):
                _tb.print_exc()
            node = NodeModel(node_id=node_id, url_template=template,
                             sample_url=admin_page.url,
                             purpose=f"(分析中止: {e})", fingerprint=fp)
        node.node_id = node_id
        node.url_template = template
        node.sample_url = admin_page.url
        node.fingerprint = fp
        node.requires_role = [role]
        node.invariant_findings = list(ctx.findings)

        # ---- the leak check: can the default role see this page?
        leak = await _check_access_as(config, browser, admin_page.url)
        if leak:
            detail = f"普通角色 {config.target.default_role} 可以访问 {template} (应为 {role} 专属)"
            node.invariant_findings.append(Finding(
                type="pattern:privilege_leak", severity="critical",
                node_id=node_id, url=admin_page.url, detail=detail, evidence=detail))
        model.nodes.append(node)
        # do not enqueue admin edges into the default-role frontier


async def _check_access_as(config: WebprobeConfig, browser: ExploreBrowser,
                           url: str) -> bool:
    """True if the page renders (not redirected) for the default role."""
    target = config.target
    try:
        page = await browser.page_for(target.default_role)
        await page.goto(url)
        await wait_stable(page, timeout=2.0)
        await browser.relogin_if_kicked(page, target.default_role)
        if "/login" in page.url:
            return False
        has_content = await page.evaluate(
            "() => document.querySelectorAll('[data-testid], a, button').length > 0")
        return bool(has_content)
    except Exception:  # noqa: BLE001
        return False


def load_requirements_texts(project_dir: Path) -> list[str]:
    req_dir = project_dir / "requirements"
    texts: list[str] = []
    if not req_dir.exists():
        return texts
    for path in sorted(req_dir.rglob("*")):
        if path.suffix in (".md", ".txt", ".yaml", ".yml"):
            texts.append(path.read_text(encoding="utf-8"))
    return texts
