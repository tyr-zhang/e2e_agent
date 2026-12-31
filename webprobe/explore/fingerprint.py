"""State fingerprinting (design §3.2) — the linchpin of exploration quality.

URL template + structural skeleton. Both are required:
  - URL template collapses /orders/A1b2 and /orders/C3d4 into /orders/:id
  - skeleton collapses listitem x 37 into listitem x N, but keeps button sets
    distinct, so "unpaid order detail" and "paid order detail" stay 2 nodes.

Pure, deterministic, and unit-tested. Selector-free by construction.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

_ID_SEGMENT = re.compile(r"^[0-9]+$")
_HEX_DASH = re.compile(r"^[0-9a-fA-F-]{8,}$")
_MIXED_ID = re.compile(r"^(?=.*[0-9])(?=.*[A-Za-z])[A-Za-z0-9_-]{8,}$")


def _is_id_segment(segment: str) -> bool:
    if _ID_SEGMENT.match(segment):
        return True
    if _HEX_DASH.match(segment) and "-" in segment:
        return True
    return bool(_MIXED_ID.match(segment))


def templatize(url: str, base_url: str = "", keep_query: list[str] | None = None) -> str:
    """Turn /orders/A1b2-3c4d into /orders/:id.

    Long hashes, UUIDs and pure numbers become :id. Query string is dropped
    except params listed in keep_query (structural params like tab=).
    """
    path = url
    if base_url and url.startswith(base_url):
        path = url[len(base_url):]
    path = path.split("#", 1)[0]
    if "?" in path:
        path, query = path.split("?", 1)
        keep = []
        for kv in query.split("&"):
            key = kv.split("=", 1)[0]
            if key in (keep_query or []):
                keep.append(kv)
        if keep:
            path = path + "?" + "&".join(sorted(keep))
    segments = [s for s in path.split("/") if s != ""]
    out = [":id" if _is_id_segment(seg) else seg for seg in segments]
    return "/" + "/".join(out)


def skeleton_from_a11y(tree: dict[str, Any] | None, strip_roles: list[str] | None = None) -> list[Any]:
    """Keep only the a11y tree's skeleton: role, level, landmark, field type.

    Text content, names, values and aria-label values are dropped (they are
    page noise); runs of same-role siblings collapse to a single marker.
    """
    strip_roles = strip_roles or ["generic"]

    def walk(node: dict[str, Any]) -> list[Any]:
        role = node.get("role", "")
        if role in strip_roles:
            merged: list[Any] = []
            for child in node.get("children", []) or []:
                merged.extend(walk(child))
            return merged
        entry: Any = {"role": role}
        if "level" in node and node["level"] is not None:
            entry["level"] = node["level"]
        if node.get("name") and role in {"banner", "main", "navigation", "contentinfo",
                                          "complementary", "form", "region", "search"}:
            entry["landmark"] = node["name"]
        if role in {"textbox", "spinbutton", "checkbox", "radio", "combobox", "listbox",
                    "slider", "searchbox"}:
            entry["field"] = True
        children = [c for c in (node.get("children", []) or [])]
        kids = []
        for child in children:
            kids.extend(walk(child))
        # collapse consecutive same-role siblings: listitem x37 -> ("listitem", "N")
        collapsed: list[Any] = []
        for item in kids:
            if collapsed and isinstance(collapsed[-1], dict) and isinstance(item, dict) \
                    and collapsed[-1] == item:
                prev = collapsed.pop()
                collapsed.append((prev.get("role"), "N"))
                continue
            if collapsed and isinstance(collapsed[-1], tuple) and isinstance(item, dict) \
                    and collapsed[-1][0] == item.get("role"):
                continue
            collapsed.append(item)
        if kids and collapsed and isinstance(collapsed[0], dict):
            pass
        if collapsed:
            entry["children"] = collapsed
        return [entry]

    if not tree:
        return []
    return walk(tree)


def fingerprint(url_template: str, skeleton: list[Any]) -> str:
    import json

    payload = json.dumps({"u": url_template, "s": skeleton}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]
