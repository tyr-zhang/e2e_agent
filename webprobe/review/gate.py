"""The review gate (design §4.3) — human attention, redistributed.

Hard rules enforced HERE, at API level, not by reviewer discipline:
  - specs with unfilled `observed` assertions can never be approved
    (single or batch) — GateError
  - batch approval is lane-A only; any unfilled observed in the batch
    rejects the whole batch
  - observed assertions carry no pre-filled expect — the schema forbids it,
    the gate re-verifies it
  - approval inheritance rides on the semantic hash (selectors excluded)
"""

from __future__ import annotations

from datetime import UTC, datetime

from ..schemas import DefectCandidate, TestSpec
from .state import StateError, can_transition, transition


class GateError(ValueError):
    """API-level rejection (the CLI surfaces this; HTTP would be 409)."""


class ReviewGate:
    def __init__(self, specs: list[TestSpec] | None = None,
                 defects: list[DefectCandidate] | None = None):
        self.specs: list[TestSpec] = specs or []
        self.defects: list[DefectCandidate] = defects or []

    # ---- lookups ---------------------------------------------------------

    def spec(self, spec_id: str) -> TestSpec:
        found = next((s for s in self.specs if s.id == spec_id), None)
        if found is None:
            raise GateError(f"unknown spec: {spec_id}")
        return found

    def defect(self, defect_id: str) -> DefectCandidate:
        found = next((d for d in self.defects if d.id == defect_id), None)
        if found is None:
            raise GateError(f"unknown defect: {defect_id}")
        return found

    def defects_pending(self) -> list[DefectCandidate]:
        """§4.3.5 — the defect queue that must be cleared first."""
        return [d for d in self.defects if d.status == "candidate"]

    def review_open(self) -> bool:
        return not self.defects_pending()

    def lanes(self) -> dict[str, list[dict]]:
        """§4.3.2 三泳道. Lane B non-empty ⇒ expensive human judgment needed."""
        out: dict[str, list[dict]] = {"A": [], "B": [], "C": []}
        for spec in self.specs:
            if spec.status in ("draft", "needs_review"):
                out[spec.lane()].append(spec.review_summary())
        return out

    # ---- expectation filling (§4.3.3) ------------------------------------

    def fill_expectation(self, spec_id: str, assertion_id: str, expect: str,
                         by: str = "reviewer") -> TestSpec:
        spec = self.spec(spec_id)
        if spec.status not in ("draft", "needs_review"):
            raise GateError(f"{spec_id} 状态为 {spec.status}，不能填写期望值")
        assertion = next((a for a in spec.assertions if a.assertion_id == assertion_id), None)
        if assertion is None:
            raise GateError(f"unknown assertion: {assertion_id}")
        if assertion.source != "observed":
            raise GateError("仅 observed 断言需要填写期望值")
        if assertion.is_frozen:
            raise GateError(
                "frozen 断言的期望值已由缺陷裁决固定；"
                "若对应缺陷已修复，请先调用 on_defect_fixed 解除固化再填写"
            )
        if not expect.strip():
            raise GateError("期望值不能为空 — 留空意味着无人做出判断")
        assertion.expect = expect.strip()
        assertion.filled_by = by
        spec.semantic_hash = spec.compute_semantic_hash()
        return spec

    # ---- approval (§4.3.7, §4.3.8) ---------------------------------------

    def approve(self, spec_id: str, by: str, dwell_ms: int = 0) -> TestSpec:
        spec = self.spec(spec_id)
        self._assert_fillable(spec, batch=False)
        if spec.status not in ("draft", "needs_review"):
            raise GateError(f"{spec_id} 状态为 {spec.status}，不能 approve")
        observed = spec.observed_assertions()
        spec.review = spec.review.model_copy(update={
            "approved_by": by,
            "approved_at": datetime.now(UTC).isoformat(),
            "dwell_ms": dwell_ms,
            "observed_total": len(observed),
            "observed_filled": sum(1 for a in observed if a.expect is not None),
            "batch": False,
        })
        return transition(spec, "approved", "")

    def batch_approve(self, spec_ids: list[str], by: str) -> list[TestSpec]:
        """Lane A only. Any unfilled observed anywhere in the batch ⇒ the
        whole batch is rejected (the design's API-level hard rule)."""
        specs = [self.spec(sid) for sid in spec_ids]
        problems = [s.id for s in specs if s.unfilled_observed()]
        if problems:
            raise GateError(
                "批量通过被拒绝：以下 spec 含未填写期望值的 observed 断言: "
                + ", ".join(problems)
            )
        lane_b = [s.id for s in specs if s.lane() == "B"]
        if lane_b:
            raise GateError("批量通过仅限泳道 A: " + ", ".join(lane_b))
        for spec in specs:
            if spec.status not in ("draft", "needs_review"):
                raise GateError(f"{spec.id} 状态为 {spec.status}")
        for spec in specs:
            spec.review = spec.review.model_copy(update={
                "approved_by": by, "batch": True, "dwell_ms": 0,
                "approved_at": datetime.now(UTC).isoformat(),
                "observed_total": 0, "observed_filled": 0,
            })
            transition(spec, "approved", "")
        return specs

    def reject(self, spec_id: str, reason: str) -> TestSpec:
        spec = self.spec(spec_id)
        if not reason.strip():
            raise GateError("拒绝须附理由")
        return transition(spec, "rejected", reason)

    def _assert_fillable(self, spec: TestSpec, batch: bool) -> None:
        unfilled = spec.unfilled_observed()
        if unfilled:
            raise GateError(
                f"{spec.id} 存在未填写期望值的 observed 断言 "
                f"({', '.join(a.assertion_id for a in unfilled)})，禁止 approve"
            )

    # ---- defect queue (§4.3.5) -------------------------------------------

    def add_defect(self, defect: DefectCandidate) -> DefectCandidate:
        existing = next((d for d in self.defects if d.id == defect.id), None)
        if existing:
            return existing
        self.defects.append(defect)
        return defect

    def raise_defect(self, spec_id: str, reason: str, detail: str = "") -> DefectCandidate:
        """§9.2 ④ [这是缺陷] — the spec review's escape hatch: requirement
        right, app wrong ⇒ defect, not a test."""
        spec = self.spec(spec_id)
        seq = len(self.defects) + 1
        defect = DefectCandidate(
            id=f"DEF-{seq:04d}",
            title=f"[review] {spec.title}",
            source="review",
            node_id=spec.steps[0].node if spec.steps else None,
            detail=detail or reason,
            evidence=reason,
            spec_id=spec.id,
            requirements=list(spec.requirements),
            repro_steps=[s.action for s in spec.steps],
        )
        self.defects.append(defect)
        transition(spec, "defect_candidate", reason)
        return defect

    def resolve_defect(self, defect_id: str, action: str, reason: str = "",
                       by: str = "reviewer") -> DefectCandidate:
        defect = self.defect(defect_id)
        if defect.status != "candidate":
            raise GateError(f"{defect_id} 已裁决为 {defect.status}")
        if not reason.strip() and action != "confirm":
            raise GateError("won't fix / 误报须附理由")
        if action == "confirm":
            defect.status = "confirmed"
        elif action in ("wont_fix", "wont-fix"):
            defect.status = "wont_fix"
            self._freeze_matching_observed(defect, reason)
        elif action in ("false_positive", "false-positive"):
            defect.status = "false_positive"
        else:
            raise GateError(f"unknown action: {action}")
        defect.resolution_reason = reason
        defect.resolved_by = by
        if defect.spec_id:
            spec = next((s for s in self.specs if s.id == defect.spec_id), None)
            if spec and spec.status == "defect_candidate" and action != "confirm":
                transition(spec, "draft", f"缺陷 {defect_id} {action}")
        return defect

    def _freeze_matching_observed(self, defect: DefectCandidate, reason: str) -> None:
        """won't fix ⇒ the spec's unfilled observed assertions freeze, each
        with a visible marker (§4.3.5). They are reported separately forever
        after, never counted as "working as intended"."""
        if not defect.spec_id:
            return
        spec = next((s for s in self.specs if s.id == defect.spec_id), None)
        if spec is None:
            return
        for assertion in spec.observed_assertions():
            if assertion.is_frozen or assertion.expect is not None:
                continue
            assertion.expect = assertion.observed
            assertion.frozen_known_issue = defect.id
            assertion.frozen_reason = reason
        spec.semantic_hash = spec.compute_semantic_hash()

    def on_defect_fixed(self, defect_id: str) -> list[TestSpec]:
        """§4.3.6 ④ — the frozen bug got fixed ⇒ specs go back under review.

        Unfreeze the assertion and clear the buggy expectation so the reviewer
        can enter the corrected value through the normal lane-B fill path.
        """
        affected = []
        for spec in self.specs:
            frozen = [a for a in spec.assertions if a.frozen_known_issue == defect_id]
            if frozen and spec.status in ("active", "approved", "quarantine"):
                for assertion in frozen:
                    assertion.frozen_known_issue = None
                    assertion.frozen_reason = None
                    assertion.expect = None
                    assertion.filled_by = None
                spec.semantic_hash = spec.compute_semantic_hash()
                transition(spec, "needs_review", f"frozen_issue_fixed:{defect_id}")
                affected.append(spec)
        return affected

    # ---- source promotion (§9.2 ④ [查需求]) ------------------------------

    def promote_source(self, spec_id: str, assertion_id: str, requirement_id: str,
                       quote: str, expect: str) -> TestSpec:
        spec = self.spec(spec_id)
        assertion = next((a for a in spec.assertions if a.assertion_id == assertion_id), None)
        if assertion is None:
            raise GateError(f"unknown assertion: {assertion_id}")
        if assertion.source != "observed":
            raise GateError("仅 observed 断言可升级来源")
        if not (requirement_id.startswith("R-") or requirement_id.startswith("r-")):
            raise GateError("需求 ID 形如 R-087")
        if not quote.strip():
            raise GateError("升级为需求推导断言须附需求原文 quote")
        assertion.source = requirement_id
        assertion.quote = quote
        assertion.expect = expect
        assertion.question = None
        spec.semantic_hash = spec.compute_semantic_hash()
        return spec

    # ---- codegen / first-run states (§5.3) --------------------------------

    def to_quarantine(self, spec_id: str) -> TestSpec:
        spec = self.spec(spec_id)
        if spec.status == "approved":
            return transition(spec, "quarantine", "codegen")
        if spec.status == "active":
            return transition(spec, "quarantine", "re-codegen")
        raise GateError(f"{spec_id} 状态为 {spec.status}，codegen 需要 approved/active")

    def confirm_first_run(self, spec_id: str, ok: bool, note: str = "") -> TestSpec:
        spec = self.spec(spec_id)
        if spec.status != "quarantine":
            raise GateError(f"{spec_id} 不在隔离期")
        if ok:
            return transition(spec, "active", note or "首次运行确认")
        return transition(spec, "draft", note or "走错路径/空断言，退回重生成")

    # ---- drift / re-review (§4.3.6, §4.3.7) -------------------------------

    def mark_needs_review(self, spec_id: str, reason: str) -> TestSpec:
        spec = self.spec(spec_id)
        if not can_transition(spec.status, "needs_review"):
            raise StateError(f"{spec.status} → needs_review 不允许 ({spec_id})")
        return transition(spec, "needs_review", reason)

    def reconcile_regeneration(self, regenerated: list[TestSpec]) -> list[str]:
        """Approval inheritance (§4.3.7): semantic hash equal ⇒ approval kept;
        any semantic change ⇒ needs_review. Selectors never enter the hash,
        so self-healing and re-codegen never invalidate approvals."""
        notes = []
        by_id = {s.id: s for s in self.specs}
        for new_spec in regenerated:
            new_spec.semantic_hash = new_spec.compute_semantic_hash()
            old = by_id.get(new_spec.id)
            if old is not None and not old.semantic_hash:
                old.semantic_hash = old.compute_semantic_hash()
            if old is None:
                new_spec.status = "draft"
                by_id[new_spec.id] = new_spec
                notes.append(f"{new_spec.id}: 新用例 → draft")
                continue
            if old.semantic_hash == new_spec.semantic_hash:
                new_spec.status = old.status
                new_spec.review = old.review.model_copy()
                new_spec.status_reason = old.status_reason
                notes.append(f"{new_spec.id}: approval 保留(语义未变)")
            else:
                if old.status in ("approved", "active", "quarantine"):
                    new_spec.status = "needs_review"
                    new_spec.status_reason = "语义哈希变化: 步骤或断言变更"
                else:
                    new_spec.status = old.status
                notes.append(f"{new_spec.id}: 语义变化 → {new_spec.status}")
            by_id[new_spec.id] = new_spec
        self.specs = list(by_id.values())
        return notes

    # ---- quality metrics (§4.3.8) -----------------------------------------

    def review_quality(self) -> dict:
        total_assertions = sum(len(s.assertions) for s in self.specs)
        observed = sum(len(s.observed_assertions()) for s in self.specs)
        approved = [s for s in self.specs if s.status in ("approved", "active") and s.review.approved_by]
        batch = [s for s in approved if s.review.batch]
        pending_lane_b = [s for s in self.specs if s.lane() == "B" and s.status == "draft"]
        return {
            "specs_total": len(self.specs),
            "specs_approved": len(approved),
            "observed_assertion_ratio": round(observed / total_assertions, 3) if total_assertions else 0.0,
            "batch_approved_pct": round(len(batch) / len(approved), 3) if approved else 0.0,
            "specs_pending_expectation": len(pending_lane_b),
            "defects_pending": len(self.defects_pending()),
        }

    def coverage(self, requirement_ids: list[str]) -> dict:
        """Requirement → spec mapping and the coverage gap list."""
        mapping: dict[str, list[str]] = {rid: [] for rid in requirement_ids}
        for spec in self.specs:
            if spec.status == "rejected":
                continue
            for rid in spec.requirements:
                mapping.setdefault(rid, []).append(spec.id)
        gaps = [rid for rid, specs in mapping.items() if not specs]
        return {"mapping": mapping, "gaps": gaps, "covered": len(mapping) - len(gaps),
                "total": len(mapping)}
