"""Failure deduplication (design §7.1) — 23 failures are usually 2 root causes."""

from __future__ import annotations

import re

from ..schemas import FailureRecord

LOCATOR_RE = re.compile(
    r'get_by_(?:test_id|role|label|placeholder|text|alt_text|title)\(\s*["\']([^"\']+)'
)
ERROR_KINDS = [
    ("env_error", re.compile(r"ERR_CONNECTION|Connection refused|net::ERR|ECONNREFUSED", re.I)),
    ("test_error", re.compile(r"fixture .* not found|SyntaxError|ImportError", re.I)),
    ("assertion_mismatch", re.compile(
        r"AssertionError|Locator expected|to_have_text|to_be_visible|expect\(", re.I)),
    ("locator_timeout", re.compile(r"TimeoutError|Timeout \d+ms exceeded", re.I)),
    ("invariant_violation", re.compile(r"invariant_violation", re.I)),
]


def error_kind(message: str) -> str:
    for kind, pattern in ERROR_KINDS:
        if pattern.search(message or ""):
            return kind
    return "unknown"


def failing_element(message: str) -> str | None:
    match = LOCATOR_RE.search(message or "")
    return match.group(1) if match else None


def dedup_key(failure: FailureRecord) -> str:
    """失败节点 + 元素 + 错误类型 — same-cause failures collapse to one group."""
    element = failing_element(failure.message) or failure.invariant_violations[0] \
        if failure.invariant_violations else failing_element(failure.message)
    kind = error_kind(failure.message) or (
        "invariant:" + failure.invariant_violations[0] if failure.invariant_violations else "unknown"
    )
    return f"{element or 'page'}::{kind}"


def group_failures(failures: list[FailureRecord]) -> dict[str, list[FailureRecord]]:
    groups: dict[str, list[FailureRecord]] = {}
    for failure in failures:
        groups.setdefault(dedup_key(failure), []).append(failure)
    return groups
