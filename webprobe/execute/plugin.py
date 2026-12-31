"""The execution-time pytest plugin (design §5.4).

Registered by every generated conftest via `pytest_plugins`. Two jobs:

1. `invariants` autouse fixture — attaches an InvariantCollector to the test's
   page; if the app violated invariants under the test (console errors, 5xx,
   unhandled rejections), the test FAILS even when its own assertions passed.
2. result recording — a `pytest_runtest_makereport` hook writes one JSON line
   per test to $WEBPROBE_RUN_DIR/results.jsonl (spec id from the marker,
   outcome, failure message, invariant violations).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest

from webprobe.config import InvariantConfig
from webprobe.invariants import InvariantCollector


def _run_dir() -> Path:
    return Path(os.environ.get("WEBPROBE_RUN_DIR", "runs/latest"))


def _config_path() -> Path | None:
    env = os.environ.get("WEBPROBE_INVARIANTS")
    if env and Path(env).exists():
        return Path(env)
    return None


def _spec_id_of(item) -> str:
    marker = item.get_closest_marker("spec")
    if marker and marker.args:
        return str(marker.args[0])
    return item.nodeid


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _read_only() -> bool:
    return os.environ.get("WEBPROBE_READ_ONLY", "") == "1"


def _is_read_only_exempt(url: str) -> bool:
    """Login POSTs must be allowed in read-only environments, otherwise no
    protected page can be reached. Business writes stay blocked."""
    raw = os.environ.get("WEBPROBE_READ_ONLY_EXEMPT", "")
    try:
        patterns = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        patterns = []
    if not isinstance(patterns, list):
        return False
    path = urlparse(url).path
    return any(isinstance(p, str) and re.search(p, path) for p in patterns)


def _guard_read_only(page, collector: InvariantCollector) -> None:
    """In a read-only environment every non-safe request (except login) is aborted
    at the browser layer and recorded as a critical finding, so the test fails.
    The request never reaches the server; nothing is faked as a success."""
    from webprobe.schemas import Finding

    def handler(route):
        request = route.request
        if request.method.upper() in SAFE_METHODS or _is_read_only_exempt(request.url):
            route.continue_()
            return
        collector._emit(Finding(
            type="read_only_write", severity="critical", url=request.url,
            detail=f"只读环境禁止 {request.method.upper()} 请求",
            evidence=request.url,
        ))
        route.abort("blockedbyclient")

    page.route("**/*", handler)


@pytest.fixture(autouse=True)
def invariants(request: pytest.FixtureRequest) -> InvariantCollector:
    """Autouse: every generated test gets invariant monitoring for free
    (§5.4). Attaches to the page the test actually drives — the role fixture
    (as_customer/as_admin) when present, else pytest-playwright's `page`.
    The test's own assertions may pass; invariant violations still fail it."""
    config = InvariantConfig.load(_config_path())
    collector = InvariantCollector(config)
    for name in ("as_customer", "as_admin", "page"):
        if name in request.fixturenames:
            page = request.getfixturevalue(name)
            collector.attach(page)
            collector.url = page.url
            if _read_only():
                _guard_read_only(page, collector)
            break
    request.node._webprobe_collector = collector  # type: ignore[attr-defined]
    yield collector
    violations = collector.assert_clean()
    if violations:
        summary = "; ".join(f"{v.type}: {v.detail}" for v in violations[:5])
        pytest.fail(f"invariant_violation: {summary}", pytrace=False)


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(item, call):  # noqa: ANN001
    outcome = yield
    report = outcome.get_result()
    # invariant failures surface during fixture teardown — record those too,
    # not just the call phase
    if report.when in ("call", "teardown") or (report.when == "setup" and report.failed):
        run_dir = _run_dir()
        run_dir.mkdir(parents=True, exist_ok=True)
        collector = getattr(item, "_webprobe_collector", None)
        record = {
            "nodeid": item.nodeid,
            "spec_id": _spec_id_of(item),
            "when": report.when,
            "outcome": report.outcome,
            "message": "",
            "invariant_violations": [],
        }
        if report.failed:
            longrepr = getattr(report, "longrepr", None)
            record["message"] = str(longrepr) if longrepr else "failed"
        if collector is not None:
            record["invariant_violations"] = [
                f"{v.type}: {v.detail}" for v in collector.violations()
            ]
        with open(run_dir / "results.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
