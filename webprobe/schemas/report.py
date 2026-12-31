"""Run + report structures (design §8.4)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class TestOutcome(BaseModel):
    spec_id: str
    test_node_id: str = ""
    outcome: Literal["passed", "failed", "flaky", "skipped", "quarantined"] = "passed"
    attempts: list[str] = Field(default_factory=list)
    message: str = ""
    invariant_violations: list[str] = Field(default_factory=list)
    trace_path: str | None = None


class RunResult(BaseModel):
    run_id: str
    specs_run: list[str] = Field(default_factory=list)
    outcomes: list[TestOutcome] = Field(default_factory=list)
    duration_s: float = 0.0
    cost_usd: float = 0.0
    # None for a complete run; "cancelled", "timeout" or "error" when stopped
    interrupted: str | None = None
    # Short pytest failure line when interrupted == "error"
    error_summary: str = ""

    def outcome_for(self, spec_id: str) -> TestOutcome | None:
        return next((o for o in self.outcomes if o.spec_id == spec_id), None)

    @property
    def passed(self) -> int:
        return sum(1 for o in self.outcomes if o.outcome == "passed")

    @property
    def failed(self) -> int:
        return sum(1 for o in self.outcomes if o.outcome == "failed")

    @property
    def flaky(self) -> int:
        return sum(1 for o in self.outcomes if o.outcome == "flaky")


class Report(BaseModel):
    """report.json per §8.4 — the machine contract of the whole system."""

    run_id: str
    verdict: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)
    failures: list[dict[str, Any]] = Field(default_factory=list)
    coverage: dict[str, Any] = Field(default_factory=dict)
    invariant_findings: list[dict[str, Any]] = Field(default_factory=list)
    frozen_known_issues: list[dict[str, Any]] = Field(default_factory=list)
    review_quality: dict[str, Any] = Field(default_factory=dict)
    new_vs_known: dict[str, Any] = Field(default_factory=dict)
    model_drift: dict[str, Any] = Field(default_factory=dict)
    trend: list[dict[str, Any]] = Field(default_factory=list)
