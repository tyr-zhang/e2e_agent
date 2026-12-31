"""Defect candidates and their adjudication (design §4.3.5).

Exploration/planning produce a defect queue that must be cleared BEFORE the
spec review opens. Adjudication options: confirmed (export issue), won't fix
(allows the matching observed assertion to freeze with a marker), or
false positive.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .app_model import Finding

DefectStatus = Literal["candidate", "confirmed", "wont_fix", "false_positive"]


class DefectCandidate(BaseModel):
    id: str
    title: str
    source: Literal["invariant", "pattern", "agent", "review"]
    pattern_id: str | None = None
    node_id: str | None = None
    url: str | None = None
    detail: str = ""
    evidence: str = ""
    screenshot: str | None = None
    repro_steps: list[str] = Field(default_factory=list)
    requirements: list[str] = Field(default_factory=list)
    spec_id: str | None = None  # set when raised from spec review
    status: DefectStatus = "candidate"
    resolution_reason: str = ""
    resolved_by: str = ""
    created_from: str = ""
    # stable identity of the exploration finding that produced this candidate,
    # so re-exploration does not re-lock the review queue with a duplicate
    finding_key: str | None = None

    @classmethod
    def from_finding(cls, finding: Finding, seq: int) -> DefectCandidate:
        title = f"[{finding.type}] {finding.detail or finding.evidence}"[:120]
        return cls(
            id=f"DEF-{seq:04d}",
            title=title,
            source="invariant" if not finding.type.startswith("pattern:") else "pattern",
            pattern_id=finding.type.split(":", 1)[1] if finding.type.startswith("pattern:") else None,
            node_id=finding.node_id,
            url=finding.url,
            detail=finding.detail,
            evidence=finding.evidence,
            finding_key=f"{finding.type}::{finding.detail}",
        )

    @classmethod
    def from_assertion(cls, assertion, spec, pattern_id: str, seq: int) -> DefectCandidate:
        return cls(
            id=f"DEF-{seq:04d}",
            title=f"[{pattern_id}] {spec.id}: {assertion.observed or assertion.target}",
            source="pattern",
            pattern_id=pattern_id,
            node_id=(assertion.target or ".").split(".", 1)[0],
            detail=assertion.observed or "",
            evidence=f"observed value: {assertion.observed!r} at {assertion.target}",
            spec_id=spec.id,
            requirements=list(spec.requirements),
            repro_steps=[s.action for s in spec.steps],
        )
