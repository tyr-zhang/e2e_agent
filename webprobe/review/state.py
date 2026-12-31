"""Spec status state machine (design §4.3.6).

    draft ──review──→ approved ──codegen──→ quarantine ──首次运行确认──→ active
      │                                          │
      ├─→ rejected                               └─→(走错路径/空断言)──→ draft
      └─→ defect_candidate ──(won't fix)──→ draft(带 frozen_known_issue)

    needs_review ←─ AppModel 语义变化 / 需求更新 / expectation_was_wrong /
                    frozen_known_issue 对应缺陷已修复
"""

from __future__ import annotations

from ..schemas import TestSpec

TRANSITIONS: dict[str, set[str]] = {
    "draft": {"approved", "rejected", "defect_candidate", "quarantine"},
    "approved": {"quarantine", "needs_review", "draft"},
    "defect_candidate": {"draft", "rejected"},
    "quarantine": {"active", "draft", "needs_review"},
    "active": {"needs_review", "quarantine"},
    "needs_review": {"approved", "rejected", "draft"},
    "rejected": {"draft"},
}

NEEDS_REVIEW_REASONS = {
    "model_drift": "AppModel 语义变化，影响该 spec 引用的节点/元素",
    "requirement_update": "关联需求条目更新，该 spec 的 R-xxx 断言失效",
    "expectation_was_wrong": "Triage 判定期望值本身是错的（疑似开发已修复被固化的 bug）",
    "frozen_issue_fixed": "frozen_known_issue 对应的缺陷已标记修复",
}


class StateError(ValueError):
    pass


def can_transition(old: str, new: str) -> bool:
    return new in TRANSITIONS.get(old, set())


def transition(spec: TestSpec, new: str, reason: str = "") -> TestSpec:
    if not can_transition(spec.status, new):
        raise StateError(f"非法状态迁移: {spec.status} → {new} ({spec.id})")
    spec.status = new
    spec.status_reason = reason
    return spec
