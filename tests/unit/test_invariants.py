from __future__ import annotations

from webprobe.config import InvariantConfig
from webprobe.invariants import InvariantCollector
from webprobe.reason.scripted import parse_conversation


class FakeConsoleMessage:
    def __init__(self, type_, text):
        self.type = type_
        self.text = text


class FakePageError(Exception):
    pass


class FakeRequest:
    def __init__(self, method="GET"):
        self.method = method


class FakeResponse:
    def __init__(self, status, url, request=None):
        self.status = status
        self.url = url
        self.request = request or FakeRequest()


class TestInvariantCollector:
    def test_console_errors_recorded(self):
        collector = InvariantCollector(InvariantConfig(entries={}))
        collector.on_console(FakeConsoleMessage("error", "boom"))
        collector.on_console(FakeConsoleMessage("log", "fine"))
        assert len(collector.violations()) == 1
        assert collector.violations()[0].type == "console_errors"

    def test_console_ignored_patterns(self):
        collector = InvariantCollector(InvariantConfig(entries={"console_errors": {"enabled": True, "ignore": ["ResizeObserver loop"]}}))
        collector.on_console(FakeConsoleMessage("error", "ResizeObserver loop limit exceeded"))
        assert collector.violations() == []

    def test_http_5xx(self):
        collector = InvariantCollector(InvariantConfig(entries={}))
        collector.on_response(FakeResponse(500, "http://x/api/reports"))
        collector.on_response(FakeResponse(503, "http://x/api/other"))
        assert len(collector.violations()) == 2
        assert collector.violations()[0].type == "http_5xx"

    def test_http_4xx_unexpected(self):
        collector = InvariantCollector(InvariantConfig(entries={
            "http_4xx_unexpected": {"enabled": True, "allow": [401, 404]}}))
        collector.on_response(FakeResponse(403, "http://x/secret"))
        collector.on_response(FakeResponse(404, "http://x/missing"))
        assert len(collector.violations()) == 1

    def test_unhandled_rejection(self):
        collector = InvariantCollector(InvariantConfig(entries={}))
        collector.on_page_error(FakePageError("TypeError: cannot read property of undefined"))
        assert collector.violations()[0].type == "unhandled_rejection"

    def test_disabled_invariant_silent(self):
        collector = InvariantCollector(InvariantConfig(entries={"console_errors": {"enabled": False}}))
        collector.on_console(FakeConsoleMessage("error", "boom"))
        assert collector.violations() == []

    def test_note_form_bypass(self):
        collector = InvariantCollector(InvariantConfig(entries={}))
        collector.note_form_bypass("ticket form 提交成功")
        assert collector.violations()[0].type == "form_validation"

    def test_summary(self):
        collector = InvariantCollector(InvariantConfig(entries={}))
        collector.on_console(FakeConsoleMessage("error", "a"))
        collector.on_console(FakeConsoleMessage("error", "b"))
        assert collector.summary() == "console_errorsx2"


class TestParseConversation:
    def test_python_repr_tool_outputs(self):
        """The SDK stringifies dict tool returns via str() — parse those."""
        items = [
            {"role": "user", "content": "task"},
            {"type": "function_call", "call_id": "c1", "name": "get_dom_outline",
             "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c1",
             "output": "{'url': 'http://x/orders', 'elements': [{'a': 1}]}"},
        ]
        parsed = parse_conversation(items)
        assert parsed["task"] == "task"
        name, payload = parsed["tool_outputs"][0]
        assert name == "get_dom_outline"
        assert payload["url"] == "http://x/orders"

    def test_json_outputs(self):
        items = [
            {"type": "function_call", "call_id": "c2", "name": "probe", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c2",
             "output": '{"probes": [1, 2]}'},
        ]
        parsed = parse_conversation(items)
        assert parsed["tool_outputs"][0][1] == {"probes": [1, 2]}

    def test_wrapped_result_repr(self):
        items = [
            {"type": "function_call", "call_id": "c3", "name": "t", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "c3",
             "output": '{"result": "{\'k\': 1}"}'},
        ]
        parsed = parse_conversation(items)
        assert parsed["tool_outputs"][0][1] == {"k": 1}
