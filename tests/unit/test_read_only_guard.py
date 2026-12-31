"""Read-only environments: a write is aborted at the browser layer and recorded
as a critical finding (so the test fails). It is never answered with a fake
success."""

from __future__ import annotations

from webprobe.config import InvariantConfig
from webprobe.execute import plugin
from webprobe.invariants import InvariantCollector


class _Route:
    def __init__(self, method: str, url: str):
        self.request = type("R", (), {"method": method, "url": url})()
        self.aborted: str | None = None
        self.continued = False
        self.fulfilled = False

    def abort(self, reason: str):
        self.aborted = reason

    def continue_(self):
        self.continued = True

    def fulfill(self, **_kwargs):  # must never be called
        self.fulfilled = True


class _Page:
    def __init__(self):
        self.handler = None

    def route(self, _pattern, handler):
        self.handler = handler


def _armed(monkeypatch, read_only: bool):
    monkeypatch.setenv("WEBPROBE_READ_ONLY", "1" if read_only else "0")
    page = _Page()
    collector = InvariantCollector(InvariantConfig())
    plugin._guard_read_only(page, collector)
    return page.handler, collector


def test_write_is_aborted_and_recorded(monkeypatch):
    handler, collector = _armed(monkeypatch, read_only=True)
    route = _Route("POST", "https://shop.example.com/api/cart")
    handler(route)
    assert route.aborted == "blockedbyclient"
    assert route.continued is False and route.fulfilled is False
    assert [f.type for f in collector.findings] == ["read_only_write"]
    assert collector.findings[0].severity == "critical"


def test_reads_pass_through_untouched(monkeypatch):
    handler, collector = _armed(monkeypatch, read_only=True)
    route = _Route("GET", "https://shop.example.com/")
    handler(route)
    assert route.continued and route.aborted is None
    assert collector.findings == []


def test_no_fabricated_success_for_any_method(monkeypatch):
    handler, _ = _armed(monkeypatch, read_only=True)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        route = _Route(method, "https://shop.example.com/x")
        handler(route)
        assert route.fulfilled is False, method
        assert route.aborted == "blockedbyclient", method


def test_guard_is_only_armed_when_read_only(monkeypatch):
    # plugin only calls _guard_read_only when WEBPROBE_READ_ONLY=1; the flag
    # helper is the single switch
    monkeypatch.setenv("WEBPROBE_READ_ONLY", "0")
    assert plugin._read_only() is False
    monkeypatch.setenv("WEBPROBE_READ_ONLY", "1")
    assert plugin._read_only() is True
