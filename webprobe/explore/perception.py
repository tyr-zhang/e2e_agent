"""Perception (design §3.4): a11y tree first, DOM outline, screenshots on demand.

The dom outline is the workhorse: it carries exactly what selector synthesis
needs (testid, role, accessible name, form structure) and nothing else.
Elements are collapsed by shape so a 12-row order list yields one element,
matching the structural fingerprint's collapse rule.
"""

from __future__ import annotations

import re
from typing import Any

INTERACTIVE_SELECTOR = (
    "a, button, input, select, textarea, [role], [onclick], form, [data-testid], [data-test]"
)

DOM_OUTLINE_JS = """
() => {
  const INTERACTIVE = 'a, button, input, select, textarea, [role], [onclick], form, [data-testid], [data-test]';
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const nameOf = (el) => {
    const aria = el.getAttribute('aria-label');
    if (aria) return aria;
    const labelledby = el.getAttribute('aria-labelledby');
    if (labelledby) {
      const lbl = document.getElementById(labelledby);
      if (lbl && lbl.textContent.trim()) return lbl.textContent.trim();
    }
    if (el.tagName === 'INPUT' || el.tagName === 'SELECT' || el.tagName === 'TEXTAREA') {
      const id = el.id;
      if (id) {
        const lbl = document.querySelector(`label[for="${id}"]`);
        if (lbl && lbl.textContent.trim()) return lbl.textContent.trim();
      }
      const closest = el.closest('label');
      if (closest && closest.textContent.trim()) return closest.textContent.trim();
      return el.getAttribute('placeholder') || '';
    }
    return (el.innerText || '').trim().slice(0, 120);
  };
  const roleOf = (el) => {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    const map = {a: 'link', button: 'button', input: 'textbox', select: 'combobox',
                 textarea: 'textbox', form: 'form', table: 'table', ul: 'list',
                 ol: 'list', li: 'listitem', h1: 'heading', h2: 'heading', h3: 'heading'};
    if (tag === 'input') {
      const type = (el.getAttribute('type') || 'text').toLowerCase();
      if (type === 'checkbox') return 'checkbox';
      if (type === 'radio') return 'radio';
      if (type === 'button' || type === 'submit') return 'button';
    }
    return map[tag] || 'generic';
  };
  const out = [];
  document.querySelectorAll(INTERACTIVE).forEach((el) => {
    if (!visible(el)) return;
    const form = el.closest('form');
    out.push({
      tag: el.tagName.toLowerCase(),
      role: roleOf(el),
      name: nameOf(el),
      testid: el.getAttribute('data-testid') || el.getAttribute('data-test') || null,
      placeholder: el.getAttribute('placeholder') || null,
      type: el.getAttribute('type') || null,
      required: el.hasAttribute('required') || el.getAttribute('aria-required') === 'true',
      href: el.tagName === 'A' ? el.getAttribute('href') : null,
      form: form ? (form.getAttribute('data-testid') || form.id || 'form-' + Array.from(document.forms).indexOf(form)) : null,
      form_action: form ? form.getAttribute('action') : null,
      text: (el.innerText || '').trim().slice(0, 200),
    });
  });
  const forms = Array.from(document.forms).map((f, i) => ({
    id: f.getAttribute('data-testid') || f.id || 'form-' + i,
    action: f.getAttribute('action') || window.location.pathname,
    method: (f.getAttribute('method') || 'get').toUpperCase(),
    fields: Array.from(f.querySelectorAll('input, select, textarea')).filter(visible).map((el) => ({
      tag: el.tagName.toLowerCase(), name: el.getAttribute('name') || el.id || '',
      label: nameOf(el), type: el.getAttribute('type') || 'text',
      required: el.hasAttribute('required'), testid: el.getAttribute('data-testid') || null,
      placeholder: el.getAttribute('placeholder') || null,
    })),
    submit_label: (f.querySelector('button[type=submit], button:not([type])')?.innerText || '').trim(),
  }));
  return {url: window.location.href, title: document.title, elements: out, forms: forms};
}
"""


async def get_dom_outline(page) -> dict[str, Any]:
    return await page.evaluate(DOM_OUTLINE_JS)


async def get_a11y_tree(page) -> dict[str, Any] | None:
    """The accessibility tree via Playwright's aria snapshot (the
    `page.accessibility` API was removed; `aria_snapshot()` is its modern
    replacement — a YAML-ish role/name outline we parse into a tree)."""
    import re as _re

    try:
        snap = await page.locator("body").aria_snapshot()
    except Exception:
        return None
    if not snap:
        return None
    root: dict[str, Any] = {"role": "root", "children": []}
    stack: list[tuple[int, dict]] = [(-1, root)]
    for line in snap.splitlines():
        stripped = line.strip()
        if not stripped.startswith("-"):
            continue
        indent = len(line) - len(line.lstrip())
        item = stripped[1:].strip()
        match = _re.match(r'^([a-z]+)(?:\s+"([^"]*)")?(.*)$', item)
        if not match:
            continue
        role, name, rest = match.group(1), match.group(2) or "", match.group(3) or ""
        if not name and rest.startswith(":"):
            # text-content nodes: `- paragraph: 轻便可靠`
            name = rest[1:].strip()
            rest = ""
        node: dict[str, Any] = {"role": role, "name": name, "children": []}
        level_match = _re.search(r"\[level=(\d+)\]", rest)
        if level_match:
            node["level"] = int(level_match.group(1))
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack[-1][1]["children"].append(node)
        stack.append((indent, node))
    return root if root["children"] else None


_NUM_RE = re.compile(r"\d+")


def collapse_elements(outline: dict[str, Any]) -> list[dict[str, Any]]:
    """Collapse same-shape repeated elements (ORD-1001..1012 → one entry).

    Key: tag + role + testid + name with digits templated. A 12-row order
    table therefore models as ONE link element, mirroring the node-level
    fingerprint collapse.
    """
    collapsed: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw_index, el in enumerate(outline.get("elements", [])):
        name_tmpl = _NUM_RE.sub(":num", el.get("name") or "")
        key = f"{el.get('tag')}|{el.get('role')}|{el.get('testid') or ''}|{name_tmpl}|{el.get('form') or ''}"
        if key in collapsed:
            collapsed[key]["count"] += 1
            collapsed[key]["raw_indices"].append(raw_index)
            continue
        entry = dict(el)
        entry["count"] = 1
        entry["name_template"] = name_tmpl
        entry["raw_indices"] = [raw_index]
        collapsed[key] = entry
        order.append(key)
    return [collapsed[k] for k in order]


def element_id_for(entry: dict[str, Any], index: int) -> str:
    if entry.get("testid"):
        return _slug(entry["testid"])
    name = entry.get("name_template") or entry.get("name") or ""
    kind = _slug(entry.get("tag") or "el")
    return f"{_slug(name) or kind}_{index}"


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", str(text)).strip("_").lower()
    return slug[:60]
