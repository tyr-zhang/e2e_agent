"""Run-to-run comparison (product design §4 "报告与趋势").

Pure function over two RunResults, so it can be computed on demand from the
stored run_result.json files. A case is compared by spec id. The categories
are the ones a reviewer acts on:

    regressed      passed before, fails now        → look at this first
    fixed          failed before, passes now       → confirm, then close the issue
    still_failing  failed before, fails now        → known, unchanged
    added          not in the previous run         → new coverage
    removed        in the previous run, not now    → coverage dropped
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .schemas import RunResult

FAILING = {"failed", "flaky"}


@dataclass
class Comparison:
    baseline_run: str | None
    run: str
    regressed: list[str] = field(default_factory=list)
    fixed: list[str] = field(default_factory=list)
    still_failing: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "baseline_run": self.baseline_run, "run": self.run,
            "regressed": self.regressed, "fixed": self.fixed,
            "still_failing": self.still_failing, "added": self.added,
            "removed": self.removed,
            "has_baseline": self.baseline_run is not None,
        }


def compare(current: RunResult, baseline: RunResult | None) -> Comparison:
    out = Comparison(baseline_run=baseline.run_id if baseline else None, run=current.run_id)
    now = {o.spec_id: o.outcome for o in current.outcomes}
    if baseline is None:
        return out
    before = {o.spec_id: o.outcome for o in baseline.outcomes}
    for spec_id in sorted(now):
        if spec_id not in before:
            out.added.append(spec_id)
            continue
        was, is_ = before[spec_id], now[spec_id]
        if was == "passed" and is_ in FAILING:
            out.regressed.append(spec_id)
        elif was in FAILING and is_ == "passed":
            out.fixed.append(spec_id)
        elif was in FAILING and is_ in FAILING:
            out.still_failing.append(spec_id)
    out.removed = sorted(set(before) - set(now))
    return out
