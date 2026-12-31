"""Triage verdicts (design §7.1) and failure records."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

TriageCategory = Literal[
    "real_bug",
    "selector_drift",
    "expectation_was_wrong",
    "spec_outdated",
    "flaky_timing",
    "env_issue",
    "test_bug",
]


class Evidence(BaseModel):
    kind: Literal["trace", "screenshot", "network", "console", "app_model_diff", "spec", "assertion_diff"]
    detail: str


class FailureRecord(BaseModel):
    """One failed test from an execution run, before dedup/triage."""

    spec_id: str
    test_node_id: str = ""
    outcome: Literal["failed", "flaky", "error"] = "failed"
    attempts: int = 3  # runs consistent (3/3 fail) vs flaky
    attempt_outcomes: list[str] = Field(default_factory=list)
    message: str = ""
    invariant_violations: list[str] = Field(default_factory=list)
    trace_path: str | None = None


class TriageVerdict(BaseModel):
    failure: FailureRecord
    category: TriageCategory
    confidence: Literal["high", "medium", "low"] = "medium"
    root_cause: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    dedup_key: str = ""
    suggested_fix: str | None = None
    needs_review_spec: bool = False
    healable: bool = False
    affected_spec_ids: list[str] = Field(default_factory=list)


class HealPatch(BaseModel):
    """A selector-only patch produced by the healer (§7.3).

    The healer physically cannot produce anything else: it only ever emits
    one locator-line replacement per patch.
    """

    spec_id: str
    test_file: str
    element_ref: str
    old_locator: str
    new_locator: str
    verified: bool = False
    applied: bool = False
    rerun_passed: bool | None = None
    # proposed → applied | rejected. Only a human decision moves it out of proposed.
    status: Literal["proposed", "applied", "rejected"] = "proposed"
    reason: str = ""
