"""Dangerous-action interception (design §6.1).

Two hard layers, neither of them a prompt:
  1. tool-layer rule matching before any write-ish action executes
  2. network-layer interception as a backstop for anything text matching misses

The engine itself is pure and synchronous; browser integration lives in
explore/browser.py (network guard) and explore/agent.py (tool gating).
"""

from __future__ import annotations

from ..config import DangerRules
from ..schemas import BlockedAction


class BlockedActionError(RuntimeError):
    """Raised by tools when a red action was refused. The message is what the
    agent sees — per the design it must explain and redirect, not just fail."""

    def __init__(self, record: BlockedAction, reason: str):
        self.record = record
        super().__init__(
            f"BLOCKED: 该操作被判定为不可逆({reason})。已记录到 AppModel 的 danger_actions。"
            f"请继续探索其他路径。"
        )


class DangerEngine:
    def __init__(self, rules: DangerRules):
        self.rules = rules
        self.blocked: list[BlockedAction] = []

    def check_action(self, url: str, kind: str, element_name: str,
                     selector: str, attributes: dict[str, str] | None = None,
                     node_id: str | None = None, element_id: str | None = None) -> tuple[str, str]:
        """Classify a pending action. Returns (level, rule). Raises nothing."""
        level, rule = self.rules.classify_element(element_name or "", attributes)
        if level == "red":
            allow = self.rules.is_allowlisted(node=node_id, element=element_id, url=url)
            if allow is not None:
                return ("green", f"allowlist[{allow.reason}]")
        return level, rule

    def enforce_action(self, url: str, kind: str, element_name: str,
                       selector: str, attributes: dict[str, str] | None = None,
                       node_id: str | None = None, element_id: str | None = None) -> str:
        """Enforce: red -> raise BlockedActionError; yellow -> record & allow."""
        level, rule = self.check_action(url, kind, element_name, selector,
                                        attributes, node_id, element_id)
        if level == "red":
            record = BlockedAction(url=url, kind=kind, element_name=element_name,
                                   selector=selector, matched_rule=rule)
            self.blocked.append(record)
            raise BlockedActionError(record, rule)
        return level

    def check_request(self, method: str, url: str) -> tuple[str, str]:
        hit = self.rules.match_request(method, url)
        if hit and hit[0] == "red":
            allow = self.rules.is_allowlisted(url=url)
            if allow is not None:
                return ("green", f"allowlist[{allow.reason}]")
        return hit or ("green", "")
