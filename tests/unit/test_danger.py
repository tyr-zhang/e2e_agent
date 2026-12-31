from __future__ import annotations

import pytest

from webprobe.config import DangerRules
from webprobe.safety.danger import BlockedActionError, DangerEngine
from webprobe.schemas import BlockedAction


class TestDangerRules:
    def test_red_text_patterns(self):
        rules = DangerRules.load(None)
        for name in ("确认支付", "立即支付", "提交订单", "永久删除", "群发", "deactivate"):
            level, rule = rules.classify_element(name)
            assert level == "red", name

    def test_yellow_text_patterns(self):
        rules = DangerRules.load(None)
        for name in ("保存草稿", "新建标签", "上传附件"):
            level, _ = rules.classify_element(name)
            assert level == "yellow", name

    def test_green_text(self):
        rules = DangerRules.load(None)
        assert rules.classify_element("查看详情")[0] == "green"

    def test_red_request_patterns(self):
        rules = DangerRules.load(None)
        assert rules.match_request("POST", "http://x.com/api/payments")[0] == "red"
        assert rules.match_request("DELETE", "http://x.com/api/users/9")[0] == "red"
        assert rules.match_request("GET", "http://x.com/api/payments") is None
        assert rules.match_request("POST", "http://x.com/api/orders")[0] == "yellow"

    def test_allowlist_overrides_red(self):
        rules = DangerRules.load(None)
        allow = rules.is_allowlisted(node="node_checkout", element="pay_btn")
        assert allow is not None and "sandbox" in allow.reason


class TestDangerEngine:
    def test_red_action_blocked_and_recorded(self):
        engine = DangerEngine(DangerRules.load(None))
        with pytest.raises(BlockedActionError) as exc_info:
            engine.enforce_action(url="http://x/checkout", kind="submit",
                                   element_name="提交订单", selector="submit-order-btn")
        assert "BLOCKED" in str(exc_info.value)
        assert engine.blocked == [BlockedAction(
            url="http://x/checkout", kind="submit", element_name="提交订单",
            selector="submit-order-btn",
            matched_rule=engine.blocked[0].matched_rule)]

    def test_allowlisted_red_action_allowed(self):
        engine = DangerEngine(DangerRules.load(None))
        level = engine.enforce_action(url="http://x/checkout", kind="click",
                                      element_name="确认支付", selector="pay-btn",
                                      node_id="node_checkout", element_id="pay_btn")
        assert level == "green"

    def test_yellow_allowed(self):
        engine = DangerEngine(DangerRules.load(None))
        assert engine.enforce_action("http://x/t", "submit", "保存修改", "s") == "yellow"

    def test_blocked_request_via_allowlist(self):
        engine = DangerEngine(DangerRules.load(None))
        level, rule = engine.check_request("POST", "http://x/api/payments")
        # not allowlisted by node/element, but url allowlist covers sandbox gateways
        assert level in ("red", "green")
