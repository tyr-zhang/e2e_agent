"""Shared domain types and closed enums for the P0 engine.

All identity/state enums are closed so deterministic code — not the model —
owns state transitions, coverage accounting and safety decisions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Platform(StrEnum):
    WEB = "web"
    ANDROID = "android"
    IOS = "ios"


class EnvironmentLevel(StrEnum):
    LOCAL = "local"
    TEST = "test"
    STAGING = "staging"
    PRODUCTION = "production"


class DangerLevel(StrEnum):
    GREEN = "green"
    YELLOW = "yellow"
    RED = "red"


class IntentType(StrEnum):
    EXPLORE = "explore"
    MAP = "map"
    VERIFY = "verify"
    REPLAY = "replay"
    HEAL = "heal"
    TRIAGE = "triage"


class Dimension(StrEnum):
    SMOKE = "smoke"
    FUNCTIONAL = "functional"
    BOUNDARY = "boundary"
    PERMISSION = "permission"
    ERROR_PATH = "error_path"
    INVARIANT = "invariant"
    ACCESSIBILITY = "accessibility"
    CROSS_PLATFORM_DIFF = "cross_platform_diff"


class IntentStatus(StrEnum):
    OPEN = "open"
    RUNNING = "running"
    DONE = "done"
    EXHAUSTED = "exhausted"
    BLOCKED = "blocked"
    PAUSED = "paused"
    STOPPED = "stopped"
    DELETED = "deleted"


class GoalStatus(StrEnum):
    PENDING = "pending"
    ACHIEVED = "achieved"
    ABANDONED = "abandoned"


class ObservationStatus(StrEnum):
    CONFIRMED = "confirmed"
    REFUTED = "refuted"


class Confidence(StrEnum):
    OBSERVED = "observed"
    INFERRED = "inferred"


class ObservationSource(StrEnum):
    UI_OBSERVATION = "ui_observation"
    NETWORK = "network"
    DEVICE_LOG = "device_log"
    HARNESS_CHECK = "harness_check"
    REQUIREMENT_DOC = "requirement_doc"
    OPERATOR_INPUT = "operator_input"
    INFERENCE = "inference"


class EvidenceRole(StrEnum):
    PROOF = "proof"
    BASELINE = "baseline"
    CONTROL = "control"
    AUXILIARY = "auxiliary"


class EvidenceKind(StrEnum):
    SCREENSHOT = "screenshot"
    TREE = "tree"
    NETWORK = "network"
    LOG = "log"
    TRACE = "trace"


class EvidenceLevel(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"
    L4 = "L4"


class VerificationStatus(StrEnum):
    UNVERIFIED = "unverified"
    VERIFIED = "verified"
    INCONCLUSIVE = "inconclusive"
    UNEVALUATED = "unevaluated"
    FALSE_POSITIVE = "false_positive"


class BasisType(StrEnum):
    INVARIANT = "invariant"
    REQUIREMENT = "requirement"
    DIFFERENTIAL = "differential"
    OBSERVATION_ONLY = "observation_only"


class CoverageResult(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NEEDS_FOLLOW_UP = "needs_follow_up"
    BLOCKED = "blocked"
    NOT_APPLICABLE = "not_applicable"


class DecisionSource(StrEnum):
    RULE = "rule"
    MODEL = "model"
    HUMAN = "human"
    SYSTEM = "system"


class GateDecision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ESCALATE = "escalate"


class SideEffects(StrEnum):
    READ = "read"
    WRITE = "write"


class TaskStatus(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    TERMINATED = "terminated"


class StopReason(StrEnum):
    DONE = "done"
    EXHAUSTED = "exhausted"
    BLOCKED = "blocked"
    STOPPED = "stopped"


@dataclass
class Budget:
    max_tokens: int = 200_000
    max_turns: int = 60
    max_actions: int = 120
    max_seconds: float = 900.0


@dataclass
class UINode:
    ref: str
    role: str
    name: str = ""
    stable_id: str = ""
    value: str = ""
    bounds: dict[str, float] = field(default_factory=dict)
    editable: bool = False
    enabled: bool = True
    danger: DangerLevel = DangerLevel.GREEN
    locator_chain: list[str] = field(default_factory=list)
    children: list[UINode] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref, "role": self.role, "name": self.name,
            "stable_id": self.stable_id, "value": self.value,
            "bounds": self.bounds, "editable": self.editable,
            "enabled": self.enabled, "danger": str(self.danger),
            "locator_chain": self.locator_chain,
            "children": [c.to_dict() for c in self.children],
        }


@dataclass
class UISnapshot:
    platform: Platform
    route: str
    tree: UINode
    screenshot: bytes = b""
    elements: list[dict[str, Any]] = field(default_factory=list)
    raw_text: str = ""
    route_template: str = ""
    skeleton: list[Any] = field(default_factory=list)
    screen_id: str = ""
    url: str = ""
    network: list[dict[str, Any]] = field(default_factory=list)
    logs: list[dict[str, Any]] = field(default_factory=list)
    diff: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": str(self.platform), "route": self.route,
            "route_template": self.route_template, "screen_id": self.screen_id,
            "url": self.url, "tree": self.tree.to_dict(),
            "elements": self.elements, "raw_text": self.raw_text,
            "network": self.network, "logs": self.logs, "diff": self.diff,
        }


@dataclass
class Action:
    kind: str
    element_ref: str = ""
    value: str = ""
    target: str = ""       # URL / screen_id / key / direction
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "element_ref": self.element_ref,
            "value": self.value, "target": self.target, "extra": self.extra,
        }


@dataclass
class ActionResult:
    ok: bool
    detail: str = ""
    snapshot: UISnapshot | None = None
    blocked: bool = False
    gate_decision: GateDecision = GateDecision.ALLOW
    gate_rule: str = ""
    approval_id: int | None = None


@dataclass
class StepRecord:
    task_id: int
    intent_id: int | None
    index: int
    action: Action
    before_screen: str = ""
    after_screen: str = ""
    evidence_ids: list[int] = field(default_factory=list)
    gate_decision: GateDecision = GateDecision.ALLOW
    gate_rule: str = ""
    time: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "intent_id": self.intent_id,
            "index": self.index, "action": self.action.to_dict(),
            "before_screen": self.before_screen, "after_screen": self.after_screen,
            "evidence_ids": self.evidence_ids,
            "gate_decision": str(self.gate_decision), "gate_rule": self.gate_rule,
            "time": self.time,
        }


@dataclass
class Intent:
    summary: str
    type: IntentType
    dimension: Dimension
    platform: Platform
    role: str = "customer"
    anchors: dict[str, Any] = field(default_factory=dict)
    requirements: list[str] = field(default_factory=list)
    side_effects: SideEffects = SideEffects.READ
    data: dict[str, Any] = field(default_factory=dict)
    parent_ids: list[int] = field(default_factory=list)
    priority: int = 5
    id: int | None = None
    task_id: int | None = None
    status: IntentStatus = IntentStatus.OPEN
    claim_token: str | None = None
    claimed_by: str | None = None
    lease_until: float = 0.0
    heartbeat_at: float = 0.0
    stop_reason: StopReason | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    conversation: list[dict[str, Any]] = field(default_factory=list)
    steps_done: int = 0
    turns_done: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "task_id": self.task_id, "summary": self.summary,
            "type": str(self.type), "dimension": str(self.dimension),
            "platform": str(self.platform), "role": self.role,
            "anchors": self.anchors, "requirements": self.requirements,
            "side_effects": str(self.side_effects), "data": self.data,
            "parent_ids": self.parent_ids, "priority": self.priority,
            "status": str(self.status), "claimed_by": self.claimed_by,
            "stop_reason": str(self.stop_reason) if self.stop_reason else None,
            "steps_done": self.steps_done, "turns_done": self.turns_done,
        }
