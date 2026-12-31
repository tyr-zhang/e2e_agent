"""Heuristic pilots (deterministic reasoners) — zero-cost, hermetic mode.

Each pilot drives the same Agents SDK loop a real model would: emits tool
calls, reads tool outputs from the conversation, and finally produces the
agent's structured output. The rules below are deliberately boring and
explicit — they encode the "obvious" domain decisions, leaving genuinely
semantic judgment to the LLM mode.

Pilots:
  node_analyst_pilot — 4-turn tool choreography per node
  planner_pilot      — rule-based spec catalog from AppModel + requirements
  codegen_pilot      — deterministic template renderer
  triage_pilot       — wraps the heuristic classifier (triage/heuristic.py)
"""

from __future__ import annotations

import json
from typing import Any

from ..reason.scripted import parse_conversation

MAX_DISCOVERIES_PER_NODE = 8


# ---------------------------------------------------------------- node analyst


def node_analyst_pilot(input_items: list, output_schema: str | None,
                       tool_names: list[str]) -> tuple[str, Any]:
    conv = parse_conversation(input_items)
    outputs = conv["tool_outputs"]
    seen_tools = {name for name, _ in outputs}

    if "get_dom_outline" not in seen_tools:
        return "tools", [("get_dom_outline", {}), ("get_a11y_tree", {})]

    if "probe_selectors" not in seen_tools:
        outline = _last_output(outputs, "get_dom_outline")
        calls: list[tuple[str, dict]] = [
            ("probe_selectors", {"indices": list(range(len(outline.get("elements", []))))})
        ]
        for form in outline.get("forms", []):
            sample = _sample_values(form)
            calls.append(("inspect_form", {
                "form_id": form.get("id"),
                "values": [{"key": k, "value": v} for k, v in sample.items()],
            }))
        return "tools", calls

    if "discover_edge" not in seen_tools and "get_page_state" not in seen_tools:
        # one instance per collapsed shape; submit buttons already exercised
        outline = _last_output(outputs, "get_dom_outline")
        calls: list[tuple[str, dict]] = []
        for el in outline.get("elements", []):
            if len(calls) >= MAX_DISCOVERIES_PER_NODE:
                break
            if el.get("tag") not in ("a", "button") and el.get("role") not in ("button", "link"):
                continue
            if "提交" in (el.get("name") or "") or el.get("danger") == "red":
                continue
            raw_indices = el.get("raw_indices") or []
            if raw_indices:
                calls.append(("discover_edge", {"raw_index": raw_indices[0]}))
        if not calls:
            return "tools", [("get_page_state", {})]
        return "tools", calls

    if "discover_edge" in seen_tools and "get_page_state" not in seen_tools:
        # sample a second instance of the first repeated shape (list rows)
        outline = _last_output(outputs, "get_dom_outline")
        called = {(name, args.get("raw_index")) for _cid, name, args in conv["calls"]
                  if name == "discover_edge"}
        for el in outline.get("elements", []):
            if el.get("tag") == "a" and len(el.get("raw_indices") or []) > 1:
                second = el["raw_indices"][1]
                if ("discover_edge", second) not in called:
                    return "tools", [("discover_edge", {"raw_index": second})]
                break
        return "tools", [("get_page_state", {})]

    return "final", _build_node_model(conv)


def _last_output(outputs: list[tuple[str, Any]], name: str) -> dict:
    for tool_name, payload in reversed(outputs):
        if tool_name == name and isinstance(payload, dict):
            return payload
    return {}


def _sample_values(form: dict) -> dict[str, str]:
    """Representative sample values: coupon-like fields get a code that
    exceeds the demo order total; everything else is left empty so the
    required-field invariant actually gets exercised."""
    values: dict[str, str] = {}
    for fld in form.get("fields", []):
        key = fld.get("testid") or fld.get("name")
        label = (fld.get("label") or "") + (fld.get("placeholder") or "")
        if any(k in label.lower() for k in ("优惠", "coupon", "promo")):
            values[key] = "FULL100"
    return values


def _build_node_model(conv: dict) -> dict:
    outputs = conv["tool_outputs"]
    task = _parse_task(conv["task"])
    outline = _last_output(outputs, "get_dom_outline")
    probes = _last_output(outputs, "probe_selectors").get("probes", [])
    page_state = _last_output(outputs, "get_page_state")

    elements = []
    observed_texts: dict[str, str] = {}
    for probe in probes:
        element_id = probe.get("element_id")
        index = probe.get("index")
        outline_el = next((e for e in outline.get("elements", [])
                           if e.get("index") == index), {})
        candidates = [
            {"strategy": c["strategy"], "value": c["value"],
             "unique": c.get("unique", False),
             "stability": _stability(c["strategy"])}
            for c in probe.get("candidates", [])
        ]
        if not candidates:
            continue
        elements.append({
            "element_id": element_id,
            "role": outline_el.get("role") or "generic",
            "name": outline_el.get("name") or "",
            "kind": _kind_of(outline_el),
            "selectors": candidates,
            "danger": outline_el.get("danger", "green"),
            "count": outline_el.get("count", 1),
        })
    # observed texts from testid'd display elements (spans, divs)
    for el in outline.get("elements", []):
        if el.get("testid") and el.get("tag") not in ("a", "button", "input", "select", "textarea"):
            eid = el.get("element_id")
            if eid not in observed_texts:
                observed_texts[eid] = el.get("name") or ""

    # merge display texts seen during form inspection — the post-action
    # observation is the informative one, so it overrides the load-time value
    for tool_name, payload in outputs:
        if tool_name == "inspect_form" and isinstance(payload, dict):
            for tid, text in (payload.get("texts") or {}).items():
                observed_texts[_slug(tid)] = text

    forms = []
    for form in outline.get("forms", []):
        fields = [
            {"field_id": _slug(f.get("testid") or f.get("name") or f.get("label") or "field"),
             "label": f.get("label"), "input_type": f.get("type") or "text",
             "required": bool(f.get("required")),
             "validation": "required" if f.get("required") else None}
            for f in form.get("fields", [])
        ]
        submit_label = form.get("submit_label") or ""
        submit_element = next(
            (e["element_id"] for e in elements
             if submit_label and submit_label in (e.get("name") or "")
             and e.get("kind") == "button"),
            None)
        forms.append({"form_id": _slug(form.get("id") or "form"),
                      "action": form.get("action"),
                      "fields": fields, "submit_element": submit_element})

    edges = []
    for tool_name, payload in outputs:
        if tool_name == "discover_edge" and isinstance(payload, dict):
            if payload.get("url_template"):
                edges.append({
                    "from_node": task.get("node_id", ""),
                    "to_hint": payload["url_template"],
                    "label": payload.get("element_name", ""),
                    "element_id": payload.get("element_id"),
                    "danger": _danger_from_name(payload),
                })
            elif payload.get("blocked"):
                edges.append({
                    "from_node": task.get("node_id", ""),
                    "to_hint": "#blocked",
                    "label": payload.get("element_name", ""),
                    "element_id": None,
                    "danger": "red",
                })

    testid_gaps = [
        f"{e['element_id']} ({e['name']}) 最佳定位方式为 {e['selectors'][0]['strategy']},建议补充 data-testid"
        for e in elements
        if e["selectors"][0]["strategy"] in ("text", "css")
    ]

    title = outline.get("title") or page_state.get("title", "")
    return {
        "node_id": task.get("node_id", ""),
        "url_template": task.get("url_template", ""),
        "sample_url": task.get("sample_url"),
        "title": title,
        "purpose": f"{title}: {len(elements)} 个交互元素, {len(forms)} 个表单, {len(edges)} 条出边",
        "requires_role": task.get("requires_role", []),
        "fingerprint": task.get("fingerprint", ""),
        "elements": elements,
        "forms": forms,
        "outgoing_edges": edges,
        "invariant_findings": [],
        "observed_texts": [{"element_id": k, "text": v} for k, v in observed_texts.items()],
        "testid_gaps": testid_gaps[:10],
        "confidence": "high",
    }


def _danger_from_name(payload: dict) -> str:
    if payload.get("danger"):
        return payload["danger"]
    return "green"


def _stability(strategy: str) -> str:
    return {"testid": "high", "role_name": "high", "label": "medium",
            "placeholder": "medium", "text": "low", "css": "low"}.get(strategy, "medium")


def _kind_of(outline_el: dict) -> str:
    role = outline_el.get("role") or ""
    tag = outline_el.get("tag") or ""
    if role == "checkbox":
        return "checkbox"
    if tag == "a" or role == "link":
        return "link"
    if tag == "button" or role == "button":
        return "button"
    if tag == "select" or role == "combobox":
        return "select"
    if tag in ("input", "textarea") or role in ("textbox", "spinbutton", "searchbox"):
        return "input"
    return "custom"


def _slug(text: str) -> str:
    import re

    return re.sub(r"[^a-zA-Z0-9]+", "_", str(text)).strip("_").lower() or "x"


def _parse_task(task_text: str) -> dict:
    try:
        return json.loads(task_text)
    except (json.JSONDecodeError, TypeError):
        # task may be wrapped in markdown or extra prose
        start, end = task_text.find("{"), task_text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(task_text[start:end + 1])
            except json.JSONDecodeError:
                pass
    return {}


# --------------------------------------------------------------------- planner


def planner_pilot(input_items: list, output_schema: str | None,
                  tool_names: list[str]) -> tuple[str, Any]:
    conv = parse_conversation(input_items)
    task = _parse_task(conv["task"])
    specs = build_spec_catalog(
        nodes=task.get("nodes", []),
        requirements=task.get("requirements", []),
        flows=task.get("flows", []),
        existing=task.get("existing_specs", []),
    )
    return "final", {"specs": specs, "notes": [
        "启发式规划: 依据 AppModel 结构与需求关键词匹配生成用例目录",
    ]}


def build_spec_catalog(nodes: list[dict], requirements: list[dict],
                       flows: list[dict], existing: list[str]) -> list[dict]:
    """Rule-based catalog (design §4.2 generation strategy):
    1. flow happy paths, 2. requirement coverage, 3. form validation,
    4. privilege matrix, 5. invariant-driven sanity specs."""
    specs: list[dict] = []
    seq = 1
    reqs = {r["id"]: r for r in requirements}

    def next_id() -> str:
        # Deterministic IDs allow run_plan to reconcile regenerated specs by ID
        # and inherit approvals via semantic hash instead of duplicating cases.
        nonlocal seq
        sid = f"CASE-{seq:04d}"
        seq += 1
        return sid

    def find_req(keywords: list[str]) -> dict | None:
        best, best_score = None, 0
        for req in reqs.values():
            score = sum(1 for k in keywords if k in (req.get("text") or ""))
            if score > best_score:
                best, best_score = req, score
        return best

    nodes_sorted = sorted(nodes, key=lambda n: n.get("url_template") or "")

    # -- 1. flow happy paths
    for flow in flows:
        first = flow.get("steps", [None])[0]
        node = next((n for n in nodes if n.get("node_id") == first), None)
        if node is None:
            continue
        target = _first_element(node)
        specs.append(_spec(
            next_id(), f"{flow.get('name', '关键流程')} 正向路径", node,
            steps=[_goto(node)],
            assertions=[{
                "kind": "element_visible", "target": target,
                "source": "invariant:critical_path",
            }] if target else [],
            requirements=[], priority="P0", risk="green",
        ))

    for node in nodes_sorted:
        node_id = node.get("node_id", "")
        observed = _observed_map(node.get("observed_texts"))
        elements = node.get("elements", [])

        # -- list coverage: repeated link shapes mean a list to count
        repeated_link = next((e for e in elements
                              if e.get("kind") == "link" and (e.get("count") or 1) > 1), None)
        if repeated_link:
            req = find_req(["列表", "展示", "全部", "条"])
            specs.append(_spec(
                next_id(), f"{node.get('title', node_id)} 列表完整展示", node,
                steps=[_goto(node)],
                assertions=[{
                    "kind": "count_gt", "target": f"{node_id}.{repeated_link['element_id']}",
                    "source": req["id"] if req else "invariant:coverage",
                    **({"quote": req["text"]} if req else {}),
                }],
                requirements=[req["id"]] if req else [],
                priority="P1", risk="green",
            ))

        # -- red (irreversible) buttons must at least be present (§1.2: 记录存在)
        for element in elements:
            if element.get("danger") == "red" and element.get("kind") == "button":
                req = find_req(["支付", "入口", "付款"])
                specs.append(_spec(
                    next_id(), f"{node.get('title', node_id)} 提供 {element.get('name')}", node,
                    steps=[_goto(node)],
                    assertions=[{
                        "kind": "element_visible",
                        "target": f"{node_id}.{element['element_id']}",
                        "source": req["id"] if req else "invariant:dangerous_action_present",
                        **({"quote": req["text"]} if req else {}),
                    }],
                    requirements=[req["id"]] if req else [],
                    priority="P0", risk="green",
                ))
                break
        for form in node.get("forms", []):
            required_fields = [f for f in form.get("fields", []) if f.get("required")]
            submit_el = form.get("submit_element")
            if not required_fields or not submit_el:
                continue
            req = find_req(["必填", "required", "校验", node.get("title", "")])
            source = (f'{req["id"]}' if req else "observed")
            specs.append(_spec(
                next_id(), f"{node.get('title', node_id)} 表单必填校验", node,
                steps=[_goto(node), {
                    "action": "提交表单(必填字段留空)",
                    "element": f"{node_id}.{submit_el}",
                }],
                assertions=[{
                    "kind": "url_is", "target": "url",
                    **({"source": source, "quote": req["text"], "expect": _url_of(node)} if req else
                       {"source": "observed", "observed": "留空提交后的实际跳转",
                        "question": "必填字段留空提交后应停留在本页吗?应跳转到哪里?"}),
                }],
                requirements=[req["id"]] if req else [],
                priority="P0", risk="yellow",
            ))

        # -- money elements: negative-money guard (R-matched or invariant)
        money_elements = [e for e in elements
                          if any(k in (e.get("element_id") or "").lower()
                                 for k in ("total", "amount", "price", "money"))]
        coupon_field = next((e for e in elements
                             if any(k in (e.get("element_id") or "").lower()
                                    for k in ("coupon", "promo"))), None)
        if money_elements:
            money = money_elements[0]
            req = find_req(["优惠", "金额", "抵扣", "总额", "负"])
            steps = [_goto(node)]
            if coupon_field is not None:
                steps.append({"action": "输入优惠券码 FULL100",
                              "element": f"{node_id}.{coupon_field['element_id']}",
                              "value": "FULL100"})
                apply_btn = next((e for e in elements
                                  if (e.get("kind") == "button")
                                  and ("apply" in (e.get("element_id") or "").lower()
                                       or "应用" in (e.get("name") or ""))), None)
                if apply_btn:
                    steps.append({"action": "点击应用",
                                  "element": f"{node_id}.{apply_btn['element_id']}"})
            assertions = [{
                "kind": "not_match", "target": f"{node_id}.{money['element_id']}",
                "expect_not": "-",
                "source": req["id"] if req else "invariant:no_negative_money",
                **({"quote": req["text"]} if req else {}),
            }]
            observed_value = observed.get(money["element_id"])
            if observed_value and not req:
                assertions.append({
                    "kind": "visible_text", "target": f"{node_id}.{money['element_id']}",
                    "source": "observed", "observed": observed_value,
                    "question": f"金额显示为 {observed_value},这是期望行为吗?若否,应显示什么?",
                })
            specs.append(_spec(
                next_id(), f"{node.get('title', node_id)} 金额不为负", node,
                steps=steps, assertions=assertions,
                requirements=[req["id"]] if req else [],
                priority="P0", risk="green",
            ))

        # -- hint/display observed assertions (the review gate's lane B feed)
        hint_elements = [e for e in elements
                         if any(k in (e.get("element_id") or "").lower()
                                for k in ("hint", "message", "msg", "tip", "notice"))]
        for hint in hint_elements[:1]:
            observed_value = observed.get(hint["element_id"])
            if not observed_value:
                continue
            specs.append(_spec(
                next_id(), f"{node.get('title', node_id)} 提示文案", node,
                steps=_goto_steps(node, coupon_field, elements, node_id),
                assertions=[{
                    "kind": "visible_text", "target": f"{node_id}.{hint['element_id']}",
                    "source": "observed", "observed": observed_value,
                    "question": f"提示文案为 {observed_value!r}。这是期望行为吗?若否,应显示什么?",
                }],
                requirements=[], priority="P1", risk="green",
            ))

        # -- 4. privilege matrix: any role-gated node gets a low-priv access
        #       check (the leak check, not just the admin-side view)
        requires = node.get("requires_role") or []
        if requires:
            req = find_req(["权限", "访问", "普通用户", "admin"])
            specs.append(_spec(
                next_id(), f"普通用户不得访问 {node.get('title', node_id)}", node,
                steps=[{"action": "导航到目标页面", "node": node_id}],
                preconditions=[{"role": "customer"}],
                assertions=[{
                    "kind": "url_is", "target": "url", "expect": "/login",
                    "source": req["id"] if req else "invariant:access_control",
                    **({"quote": req["text"]} if req else {}),
                }],
                requirements=[req["id"]] if req else [],
                priority="P0", risk="green",
            ))

        # -- 5. nodes with invariant findings → sanity spec so the invariant
        #       failure lands on a named test (invariants run via autouse)
        finding_types = set()
        for f in node.get("invariant_findings", []):
            finding_types.add(f.get("type") if isinstance(f, dict) else str(f).split(":")[0])
        if finding_types & {"console_errors", "http_5xx"}:
            target = _first_element(node)
            req = find_req(["错误", "JavaScript", "运行时", "报表", "加载"])
            specs.append(_spec(
                next_id(), f"{node.get('title', node_id)} 页面健康", node,
                steps=[_goto(node)],
                assertions=[{
                    "kind": "element_visible", "target": target,
                    "source": req["id"] if req else "invariant:console_errors",
                    **({"quote": req["text"]} if req else {}),
                }] if target else [],
                requirements=[req["id"]] if req else [],
                priority="P1", risk="green",
            ))

    return specs


def _observed_map(observed) -> dict:
    """observed_texts may be a dict (model dict) or a list of
    {element_id, text} (task JSON serialization)."""
    if isinstance(observed, dict):
        return observed
    return {o.get("element_id"): o.get("text", "") for o in observed or []}


def _goto_steps(node, coupon_field, elements, node_id):
    steps = [_goto(node)]
    if coupon_field is not None:
        steps.append({"action": "输入优惠券码 FULL100",
                      "element": f"{node_id}.{coupon_field['element_id']}",
                      "value": "FULL100"})
        apply_btn = next((e for e in elements
                          if (e.get("kind") == "button")
                          and ("apply" in (e.get("element_id") or "").lower()
                               or "应用" in (e.get("name") or ""))), None)
        if apply_btn:
            steps.append({"action": "点击应用",
                          "element": f"{node_id}.{apply_btn['element_id']}"})
    return steps


def _goto(node: dict) -> dict:
    return {"action": "导航到该页面", "node": node.get("node_id")}


def _url_of(node: dict) -> str:
    url = node.get("sample_url") or node.get("url_template") or "/"
    return url.split("?")[0]


def _first_element(node: dict) -> str | None:
    elements = node.get("elements", [])
    if not elements:
        return None
    return f"{node.get('node_id')}.{elements[0]['element_id']}"


def _spec(sid: str, title: str, node: dict, steps: list, assertions: list,
          requirements: list, priority: str, risk: str,
          preconditions: list | None = None) -> dict:
    return {
        "id": sid, "title": title, "requirements": requirements,
        "priority": priority, "risk": risk,
        "preconditions": preconditions or [{"role": "customer"}],
        "steps": steps, "assertions": assertions,
        "generated_from": "heuristic_planner",
    }


# ---------------------------------------------------------------------- codegen


def codegen_pilot(input_items: list, output_schema: str | None,
                  tool_names: list[str]) -> tuple[str, Any]:
    """The deterministic codegen path: render from the spec + AppModel in the
    task payload via the template renderer (same guardrails apply)."""
    from ..codegen.renderer import TestRenderer
    from ..schemas import AppModel, TestSpec

    conv = parse_conversation(input_items)
    task = _parse_task(conv["task"])
    spec = TestSpec(**task["spec"])
    model = AppModel(**task["model"])
    renderer = TestRenderer(model, base_url=task.get("base_url") or "")
    code = renderer.render_test(spec)
    return "final", {"code": code, "spec_id": spec.id}
