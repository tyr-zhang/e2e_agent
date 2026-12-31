"""L2 artifact: TestSpec — the intent-level test case, owned by humans.

Per design doc §2.2: TestSpec is the only real asset of this system. It
carries the human judgment of "how the app should behave". Selectors never
appear here — they live in L1 (AppModel) and L3 (generated code).

Per §4.3.2 every assertion carries a `source`, which drives how expensive
the human review is:
  - invariant:*  — absolutely true, batch-approved
  - R-xxx       — derived from a requirement, quote must be verifiable
  - observed    — no requirement basis; the ONLY source that can freeze a bug
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

SpecStatus = Literal[
    "draft", "approved", "rejected", "defect_candidate",
    "quarantine", "active", "needs_review",
]


class Step(BaseModel):
    """One intent-level step. `element` is an L1 ref: 'node_id.element_id'."""

    action: str
    node: str | None = None
    element: str | None = None
    value: str | None = None
    note: str | None = None

    @model_validator(mode="after")
    def fill_requires_element(self):
        filling = ("输入", "填写", "fill", "选择", "select", "上传")
        if any(k in self.action.lower() for k in filling) and not self.element:
            raise ValueError(f"fill-style step requires element: {self.action}")
        return self


class Assertion(BaseModel):
    kind: Literal[
        "visible_text", "not_match", "contains_text", "element_visible",
        "element_enabled", "url_is", "count_gt", "llm_judged",
    ]
    target: str | None = None  # element ref or url
    expect: str | None = None
    expect_not: str | None = None
    source: str  # invariant:* | R-xxx | observed
    quote: str | None = None
    observed: str | None = None
    question: str | None = None
    assertion_id: str = ""
    frozen_known_issue: str | None = None
    frozen_reason: str | None = None
    # set only by a human via the review gate; the planner never sets it
    filled_by: str | None = None
    # AI suggestion for an observed assertion's expectation. It is advice only:
    # it never becomes `expect` until a human accepts it through the gate.
    suggested_expect: str | None = None
    suggestion_basis: str = ""

    @model_validator(mode="after")
    def enforce_source_rules(self):
        """Design §4.3.3 — enforced at schema level, not by prompt.

        observed 断言不得由规划器预填 expect —— 只有人工填写(带 filled_by)
        或 won't-fix 裁决后的固化(§4.3.5: 必须带 frozen_known_issue 标记)可以。"""
        if self.source == "observed":
            if self.expect is not None and self.frozen_known_issue is None \
                    and not self.filled_by:
                raise ValueError("observed 断言不得预填 expect，须由人工填写"
                                 "（唯一例外: won't-fix 裁决后的 frozen 固化）")
            if self.frozen_known_issue is not None and self.expect is None:
                raise ValueError("frozen 断言必须固化期望值 (expect = 观察值)")
            if not (self.observed and self.question):
                raise ValueError("observed 断言须提供 observed 实际值与 question")
        elif self.source.startswith("R-") or self.source.startswith("r-"):
            if not self.quote:
                raise ValueError("需求推导断言须附需求原文 quote")
        elif not self.source.startswith("invariant:"):
            raise ValueError(f"未知断言来源: {self.source}")
        if self.frozen_known_issue and self.source != "observed":
            raise ValueError("frozen_known_issue 仅可用于 observed 断言")
        return self

    @property
    def is_frozen(self) -> bool:
        return self.frozen_known_issue is not None


class Precondition(BaseModel):
    role: str | None = None
    fixture: str | None = None
    description: str | None = None


class ReviewMeta(BaseModel):
    approved_by: str | None = None
    approved_at: str | None = None
    dwell_ms: int | None = None
    observed_total: int = 0
    observed_filled: int = 0
    batch: bool = False


class TestSpec(BaseModel):
    __test__ = False  # not a pytest test class

    id: str
    title: str
    requirements: list[str] = Field(default_factory=list)
    priority: Literal["P0", "P1", "P2"] = "P1"
    risk: Literal["green", "yellow", "red"] = "green"
    preconditions: list[Precondition] = Field(default_factory=list)
    steps: list[Step] = Field(default_factory=list)
    assertions: list[Assertion] = Field(default_factory=list)
    generated_from: str = ""
    semantic_hash: str = ""
    status: SpecStatus = "draft"
    status_reason: str = ""
    review: ReviewMeta = Field(default_factory=ReviewMeta)
    generated_code: str | None = None
    code_file: str | None = None

    @model_validator(mode="after")
    def assign_assertion_ids(self):
        for i, a in enumerate(self.assertions):
            if not a.assertion_id:
                a.assertion_id = f"{self.id}-A{i + 1:02d}"
        return self

    # ---- review-gate helpers -------------------------------------------

    def observed_assertions(self) -> list[Assertion]:
        return [a for a in self.assertions if a.source == "observed"]

    def unfilled_observed(self) -> list[Assertion]:
        """observed 断言必须由人工填写期望值(§4.3.3); frozen 的已由缺陷裁决填写."""
        return [
            a for a in self.observed_assertions()
            if a.expect is None and not a.is_frozen
        ]

    def has_frozen_assertions(self) -> bool:
        return any(a.is_frozen for a in self.assertions)

    def lane(self) -> Literal["A", "B", "C"]:
        """§4.3.2 三泳道:A 可批量通过,B 需填写期望值,C 需重审."""
        if self.status == "needs_review":
            return "C"
        if self.unfilled_observed():
            return "B"
        return "A"

    def compute_semantic_hash(self) -> str:
        """§4.3.7 语义哈希:覆盖步骤、输入值、前置角色、需求关联与断言,不含选择器.

        approval 的继承以此判定:选择器变化(自愈/重生成)不影响语义哈希.
        """
        payload = {
            "steps": [(s.action, s.element, s.value) for s in self.steps],
            "preconditions": [(p.role, p.fixture, p.description) for p in self.preconditions],
            "requirements": sorted(self.requirements),
            "assertions": [
                (a.kind, a.target, a.expect, a.expect_not, a.source)
                for a in sorted(self.assertions, key=lambda x: (x.kind, x.target or ""))
            ],
        }
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()[:8]

    def refresh_semantic_hash(self) -> str:
        self.semantic_hash = self.compute_semantic_hash()
        return self.semantic_hash

    def review_summary(self) -> dict[str, Any]:
        observed = self.observed_assertions()
        return {
            "id": self.id,
            "status": self.status,
            "lane": self.lane(),
            "observed_total": len(observed),
            "observed_filled": sum(1 for a in observed if a.expect is not None),
            "frozen": sum(1 for a in observed if a.is_frozen),
            "approved_by": self.review.approved_by,
        }


class SpecPlan(BaseModel):
    """Planner agent output before post-processing."""

    specs: list[TestSpec] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    generated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


def now_iso() -> str:
    return datetime.now(UTC).isoformat()
