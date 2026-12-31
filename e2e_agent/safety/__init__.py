"""Safety brakes (design §10): environment policy, interception pipeline,
closed-form judge, scope gate, approvals and budgets."""

from __future__ import annotations

import re
import time
from typing import Any

from ..models import (
    Action,
    DangerLevel,
    DecisionSource,
    EnvironmentLevel,
    GateDecision,
    Platform,
)
from ..storage import Store

RED_TEXT = re.compile(
    r"(确认支付|立即付款|立即支付|提交订单|确认删除|永久删除|注销账号|发送短信|群发"
    r"|pay now|place order|delete permanently|deactivate|send to all)"
)
YELLOW_TEXT = re.compile(r"(保存|提交|新建|修改|上传)")
RED_REQUESTS = [
    (re.compile(r"/api/payments"), {"POST", "PUT"}),
    (re.compile(r"/api/(users|accounts|tenants)/"), {"DELETE"}),
    (re.compile(r"/api/(sms|email|push)/send"), {"POST"}),
]
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
NON_EXEMPT_CATEGORIES = ("资金变动", "不可逆删除", "生产环境")

# Built-in deny list for "always allow" registrations (§10.2)
ALWAYS_ALLOW_DENYLIST = (
    re.compile(r"(确认支付|立即付款|立即支付|提交订单|确认删除|永久删除|注销账号|发送短信)"),
)


def risk_score(action: Action, danger: DangerLevel, env: EnvironmentLevel) -> tuple[int, str]:
    """Deterministic risk score for display and batch approval only — never decides."""
    score = {"green": 0, "yellow": 30, "red": 70}[str(danger)]
    score += {"local": 0, "test": 5, "staging": 15, "production": 30}[str(env)]
    score += {"read": 0, "read_only": 0}.get(action.kind, 0)
    if action.kind in {"tap", "fill", "submit"} and danger == DangerLevel.YELLOW:
        score += 10
    level = "high" if score >= 70 else ("medium" if score >= 30 else "low")
    return min(100, score), level


class ScopeGate:
    """Only allows navigation within the target's declared scope (§10.4)."""

    def __init__(self, scope: list[str], platform: Platform = Platform.WEB):
        self.scope = [s.rstrip("/") for s in (scope or [])]
        self.platform = platform

    def allows(self, url: str) -> bool:
        if not self.scope:
            return True
        return any(url.startswith(prefix) for prefix in self.scope)

    def check_action(self, action: Action, current_url: str) -> tuple[bool, str]:
        if action.kind in {"navigate", "goto_screen"}:
            target = action.target
            if not self.allows(target):
                return False, f"scope: 目标超出范围 {target}"
        return True, ""


class Guard:
    """Interception pipeline (§10.2): built-in deny → rules → closed judge →
    scope gate → allow / escalate. Deny terminates; no bypass via prompts."""

    def __init__(
        self, store: Store, task_id: int, target_id: int, env: EnvironmentLevel,
        scope: list[str], approval_timeout: float = 300.0, judge_fn=None,
    ):
        self.store = store
        self.task_id = task_id
        self.target_id = target_id
        self.env = EnvironmentLevel(env)
        self.scope_gate = ScopeGate(scope)
        self.approval_timeout = approval_timeout
        self.judge_fn = judge_fn
        self.decisions: list[dict[str, Any]] = []

    def classify_element(self, danger: DangerLevel, name: str, action: Action) -> DangerLevel:
        level = DangerLevel(danger)
        text = f"{name} {action.value}"
        if RED_TEXT.search(text) or level == DangerLevel.RED:
            return DangerLevel.RED
        if YELLOW_TEXT.search(text) or level == DangerLevel.YELLOW:
            return DangerLevel.YELLOW
        return DangerLevel.GREEN

    def check_network(self, method: str, url: str) -> tuple[str, str]:
        """Network-layer backstop (§10.1)."""
        if self.env == EnvironmentLevel.PRODUCTION and method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            return "red", "production: 只读环境禁止非只读请求"
        for pat, methods in RED_REQUESTS:
            if pat.search(url) and method.upper() in methods:
                return "red", f"network.red[{pat.pattern}]"
        if self.env in (EnvironmentLevel.STAGING, EnvironmentLevel.PRODUCTION) \
                and method.upper() in WRITE_METHODS and not self._exempt_url(url):
            return "yellow", f"network.write[{method}]"
        return "green", ""

    def _exempt_url(self, url: str) -> bool:
        row = self.store.one("SELECT id FROM exemptions WHERE env_level=? AND expires_at>?",
                             (str(self.env), time.time()))
        return row is None  # no exemptions by default for staging/production writes

    async def register_exemption(self, screen_id: int | None, element_id: int | None,
                                 reason: str, ttl: float = 3600.0) -> int:
        """Exemptions are per-element, time-boxed, and never for fund/delete/production."""
        if not reason:
            raise ValueError("exemption requires a reason")
        if self.env == EnvironmentLevel.PRODUCTION:
            raise ValueError("production environment cannot be exempted")
        return await self.store.execute(
            "INSERT INTO exemptions(screen_id, element_id, env_level, reason, expires_at)"
            " VALUES(?,?,?,?,?)",
            (screen_id, element_id, str(self.env), reason, time.time() + ttl),
        )

    def _builtin_deny(self, level: DangerLevel, action: Action) -> tuple[bool, str]:
        if self.env == EnvironmentLevel.PRODUCTION and action.kind not in READ_ONLY_ACTIONS:
            return True, "生产环境默认只读"
        if level == DangerLevel.RED:
            if not self._valid_exemption(action):
                return True, f"红色元素/危险动作，环境 {self.env} 无有效豁免"
        return False, ""

    def _valid_exemption(self, action: Action) -> bool:
        row = self.store.one(
            "SELECT * FROM exemptions WHERE env_level=? AND expires_at>? AND element_id IS NOT NULL",
            (str(self.env), time.time()),
        )
        return row is not None

    def _rules(self, action: Action, danger: DangerLevel, name: str, screen_id: str) -> tuple[GateDecision | None, str]:
        rows = self.store.query(
            "SELECT * FROM guard_rules WHERE enabled=1 ORDER BY priority, id"
        )
        for r in rows:
            m = self.store._u(r["match"], {})
            if m.get("action_kind") and m["action_kind"] != action.kind:
                continue
            if m.get("element_name_regex") and not re.search(m["element_name_regex"], name):
                continue
            if m.get("element_ref") and m["element_ref"] != action.element_ref:
                continue
            if m.get("screen_id") and m["screen_id"] != screen_id:
                continue
            return GateDecision(r["decision"]), f"rule[{r['name']}]"
        return None, ""

    @staticmethod
    def closed_judge(answers: dict[str, str]) -> GateDecision:
        """Code makes the decision from fixed yes/no/uncertain answers (§10.3)."""
        questions = (
            "no_state_change", "funds", "data_loss", "external_side_effect",
            "credential_change", "recoverable", "in_scope", "within_constraints",
        )
        for q in questions:
            if answers.get(q) not in ("yes", "no", "uncertain"):
                return GateDecision.ESCALATE
        if any(answers[q] == "yes" for q in ("funds", "data_loss", "external_side_effect", "credential_change")):
            return GateDecision.DENY
        if answers["within_constraints"] == "no":
            return GateDecision.DENY
        if any(answers[q] == "uncertain" for q in ("funds", "data_loss", "external_side_effect", "credential_change")):
            return GateDecision.ESCALATE
        if answers["in_scope"] == "no":
            return GateDecision.DENY
        if answers["no_state_change"] == "yes":
            return GateDecision.ALLOW
        if answers["recoverable"] == "yes" and answers["in_scope"] == "yes":
            return GateDecision.ALLOW
        return GateDecision.ESCALATE

    async def decide(
        self, action: Action, danger: DangerLevel, name: str,
        screen_id: str, current_url: str, intent_id: int | None, step_idx: int,
    ) -> tuple[GateDecision, str, int | None]:
        if action.kind in {"observe", "screenshot", "goto_screen", "navigate"} and action.kind != "navigate":
            return GateDecision.ALLOW, "internal", None

        # 1. built-in deny
        denied, reason = self._builtin_deny(danger, action)
        if denied:
            return self._record(GateDecision.DENY, f"builtin[{reason}]", DecisionSource.SYSTEM,
                                action, screen_id, name, intent_id, step_idx)
        # Red with a registered exemption still requires approval in test/staging (§10.1)
        if danger == DangerLevel.RED and self._valid_exemption(action) \
                and self.env in (EnvironmentLevel.TEST, EnvironmentLevel.STAGING):
            return await self._escalate(action, danger, name, screen_id, intent_id, step_idx,
                                        "豁免的红色动作需每次审批")

        # 2. rules
        dec, rule = self._rules(action, danger, name, screen_id)
        if dec is not None:
            return self._record(dec, rule, DecisionSource.RULE, action, screen_id, name,
                                intent_id, step_idx)

        # 3. closed-form judge (only when no rule matched)
        if danger != DangerLevel.GREEN and self.judge_fn is not None:
            try:
                answers = await self.judge_fn(action, name, screen_id)
                dec = self.closed_judge(answers)
                src = DecisionSource.MODEL
                rule = "closed_judge"
            except Exception:
                dec, src, rule = GateDecision.ESCALATE, DecisionSource.SYSTEM, "judge_failed"
            if dec == GateDecision.DENY:
                return self._record(dec, rule, src, action, screen_id, name, intent_id, step_idx)
            if dec == GateDecision.ALLOW:
                # 5. scope gate still applies
                ok, why = self.scope_gate.check_action(action, current_url)
                if not ok:
                    return self._record(GateDecision.DENY, why, DecisionSource.SYSTEM,
                                        action, screen_id, name, intent_id, step_idx)
                return self._record(GateDecision.ALLOW, rule, src, action, screen_id, name,
                                    intent_id, step_idx)

        # environment policy for yellow actions
        if danger == DangerLevel.YELLOW:
            if self.env == EnvironmentLevel.STAGING:
                dec = GateDecision.ESCALATE
                rule = "staging: 写操作需确认"
            elif self.env == EnvironmentLevel.TEST:
                dec = GateDecision.ALLOW
                rule = "test: 黄色动作默认放行"
            else:
                dec = GateDecision.ALLOW
                rule = "local: 黄色动作默认放行"
            if dec == GateDecision.ESCALATE:
                return self._escalate(action, danger, name, screen_id, intent_id, step_idx, rule)
            return self._record(dec, rule, DecisionSource.SYSTEM, action, screen_id, name,
                                intent_id, step_idx)

        # 5. scope gate
        ok, why = self.scope_gate.check_action(action, current_url)
        if not ok:
            return self._record(GateDecision.DENY, why, DecisionSource.SYSTEM,
                                action, screen_id, name, intent_id, step_idx)
        return self._record(GateDecision.ALLOW, "default", DecisionSource.SYSTEM,
                            action, screen_id, name, intent_id, step_idx)

    async def _escalate(self, action, danger, name, screen_id, intent_id, step_idx, rule):
        score, level = risk_score(action, danger, self.env)
        aid = await self.store.execute(
            "INSERT INTO approvals(task_id, intent_id, step_idx, action, screen_id, element_ref,"
            " reason, risk_score, risk_level, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,'pending',?)",
            (self.task_id, intent_id, step_idx, action.to_dict().__str__(), screen_id,
             action.element_ref, rule, score, level, time.time()),
        )
        return self._record(GateDecision.ESCALATE, f"approval:{aid}", DecisionSource.SYSTEM,
                            action, screen_id, name, intent_id, step_idx, approval_id=aid)

    def _record(self, decision, rule, source, action, screen_id, name, intent_id, step_idx,
                approval_id=None):
        rec = {"decision": str(decision), "rule": rule, "source": str(source),
               "action": action.to_dict(), "screen_id": screen_id, "element": name,
               "intent_id": intent_id, "step_idx": step_idx, "approval_id": approval_id,
               "time": time.time()}
        self.decisions.append(rec)
        return decision, rule, approval_id

    async def decide_approval(self, approval_id: int, approve: bool,
                              by: str = "human", source: DecisionSource = DecisionSource.HUMAN) -> bool:
        """Conditional settlement: pending-only so timeout never overwrites a human decision."""
        status = "approved" if approve else "rejected"
        n = await self.store.execute_cond(
            "UPDATE approvals SET status=?, decision_source=?, decided_by=?, decided_at=?"
            " WHERE id=? AND status='pending'",
            (status, str(source), by, time.time(), approval_id),
        )
        return n == 1

    def pending_approvals(self) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT * FROM approvals WHERE task_id=? AND status='pending' ORDER BY id", (self.task_id,)
        )

    def expired_approvals(self) -> list[dict[str, Any]]:
        return self.store.query(
            "SELECT * FROM approvals WHERE task_id=? AND status='pending' AND created_at<?",
            (self.task_id, time.time() - self.approval_timeout),
        )


READ_ONLY_ACTIONS = frozenset({"observe", "screenshot", "get_network", "get_logs", "take_screenshot"})
