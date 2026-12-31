"""Project persistence + phase orchestration.

Implements the §2.3 repo layout on disk:

    <project>/
    ├── app_model/     L1 (agent-generated, rebuildable)
    ├── specs/         L2 (human-owned: cases, defects, coverage)
    ├── tests/         L3 (generated code + _generated.lock)
    ├── requirements/  read-only inputs
    ├── config/        targets / danger / invariants / patterns / policy / model
    └── runs/          execution artifacts (not in git)
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

import yaml

from .codegen.agent import feature_dir, generate_test
from .codegen.renderer import is_stale, render_conftest, write_lock
from .config import WebprobeConfig
from .report.builder import build_report, write_report
from .review.gate import ReviewGate
from .schemas import (
    AppModel,
    DefectCandidate,
    FailureRecord,
    HealPatch,
    ModelDiff,
    Report,
    RunResult,
    TestSpec,
    TriageVerdict,
)
from .triage.dedup import group_failures
from .triage.healer import Healer
from .triage.heuristic import classify

DEFAULTS = Path(__file__).parent / "defaults"

REQUIREMENT_RE = re.compile(r"^[#*\s>-]*(R-\d+)\s*[::]\s*(.+)$", re.M)


class Project:
    def __init__(self, root: Path):
        self.root = Path(root)

    # ---- layout -----------------------------------------------------------

    @property
    def app_model_dir(self) -> Path:
        return self.root / "app_model"

    @property
    def nodes_dir(self) -> Path:
        return self.app_model_dir / "nodes"

    @property
    def snapshots_dir(self) -> Path:
        return self.app_model_dir / "snapshots"

    @property
    def specs_dir(self) -> Path:
        return self.root / "specs"

    @property
    def defects_path(self) -> Path:
        return self.specs_dir / "defects.yaml"

    @property
    def tests_dir(self) -> Path:
        return self.root / "tests"

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    @property
    def requirements_dir(self) -> Path:
        return self.root / "requirements"

    # ---- init / config -----------------------------------------------------

    @classmethod
    def init(cls, root: Path, with_demo_requirements: bool = False) -> Project:
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        (root / "config").mkdir(exist_ok=True)
        for name in ("targets.yaml", "danger_rules.yaml", "invariants.yaml",
                     "suspicious_patterns.yaml", "explore_policy.yaml", "model.yaml"):
            target = root / "config" / name
            if not target.exists():
                shutil.copy(DEFAULTS / name, target)
        for sub in ("app_model/nodes", "app_model/snapshots", "specs",
                    "tests", "requirements", "runs"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        if with_demo_requirements:
            demo_reqs = Path(__file__).parent.parent / "demo_project" / "requirements"
            if demo_reqs.exists():
                for path in demo_reqs.glob("*"):
                    shutil.copy(path, root / "requirements" / path.name)
            flows = Path(__file__).parent.parent / "demo_project" / "app_model" / "flows.yaml"
            if flows.exists():
                (root / "app_model" / "flows.yaml").parent.mkdir(exist_ok=True)
                shutil.copy(flows, root / "app_model" / "flows.yaml")
        return cls(root)

    def load_config(self, base_url: str | None = None) -> WebprobeConfig:
        config = WebprobeConfig.load(self.root)
        if base_url:
            config.target.base_url = base_url
        return config

    # ---- L1: AppModel ------------------------------------------------------

    def save_model(self, model: AppModel) -> Path:
        path = self.app_model_dir / "model.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(model.model_dump(), allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
        for node in model.nodes:
            node_path = self.nodes_dir / f"{node.node_id}.yaml"
            node_path.write_text(
                yaml.safe_dump(node.model_dump(), allow_unicode=True, sort_keys=False),
                encoding="utf-8")
        return path

    def load_model(self) -> AppModel | None:
        path = self.app_model_dir / "model.yaml"
        if not path.exists():
            return None
        return AppModel(**yaml.safe_load(path.read_text(encoding="utf-8")))

    def load_flows(self) -> list[dict]:
        path = self.app_model_dir / "flows.yaml"
        if not path.exists():
            return []
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data.get("flows", []) or []
        return data or []

    # ---- L2: specs / defects -------------------------------------------------

    def spec_path(self, spec_id: str) -> Path:
        return self.specs_dir / f"{spec_id}.yaml"

    def load_specs(self) -> list[TestSpec]:
        specs = []
        if not self.specs_dir.exists():
            return specs
        for path in sorted(self.specs_dir.glob("CASE-*.yaml")):
            specs.append(TestSpec(**yaml.safe_load(path.read_text(encoding="utf-8"))))
        return specs

    def save_spec(self, spec: TestSpec) -> Path:
        path = self.spec_path(spec.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(spec.model_dump(), allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
        return path

    def load_defects(self) -> list[DefectCandidate]:
        if not self.defects_path.exists():
            return []
        return [DefectCandidate(**d) for d in
                yaml.safe_load(self.defects_path.read_text(encoding="utf-8")) or []]

    def save_defects(self, defects: list[DefectCandidate]) -> Path:
        self.defects_path.parent.mkdir(parents=True, exist_ok=True)
        self.defects_path.write_text(
            yaml.safe_dump([d.model_dump() for d in defects], allow_unicode=True, sort_keys=False),
            encoding="utf-8")
        return self.defects_path

    def gate(self) -> ReviewGate:
        return ReviewGate(specs=self.load_specs(), defects=self.load_defects())

    def save_gate_state(self, gate: ReviewGate) -> None:
        for spec in gate.specs:
            self.save_spec(spec)
        self.save_defects(gate.defects)

    def requirements(self) -> list[dict[str, str]]:
        """Parse 'R-xxx: text' lines from requirements/ (PRD or stories)."""
        out: list[dict[str, str]] = []
        for path in sorted(self.requirements_dir.glob("*.md")) + \
                sorted(self.requirements_dir.glob("*.txt")):
            text = path.read_text(encoding="utf-8")
            for rid, body in REQUIREMENT_RE.findall(text):
                out.append({"id": rid, "text": body.strip()})
        return out

    def requirement_ids(self) -> list[str]:
        return [r["id"] for r in self.requirements()]

    # ---- phases -------------------------------------------------------------

    async def run_plan(self, config: WebprobeConfig) -> tuple[list[TestSpec], list[DefectCandidate], list[str]]:
        """Plan from the current AppModel. Exploration findings become defect
        candidates (§4.3.5: 不变量违规 + suspicious_patterns 命中), approval
        inheritance is reconciled (§4.3.7) when specs already exist."""
        from .plan.agent import PlanContext, run_planner

        model = self.load_model()
        if model is None:
            raise RuntimeError("先运行 explore 生成 AppModel")
        existing = self.load_specs()
        context = PlanContext(
            model=model,
            requirements=self.requirements(),
            flows=self.load_flows(),
            existing_spec_ids=[s.id for s in existing],
        )
        specs, defects, notes = await run_planner(config.model, context)
        defects = self._merge_finding_defects(model, defects)
        old_defects = self.load_defects()
        next_seq = _next_defect_seq(old_defects)
        for defect in defects:
            defect.id = f"DEF-{next_seq:04d}"
            next_seq += 1
        seen_findings = {d.finding_key for d in old_defects if d.finding_key}
        gate = ReviewGate(specs=existing, defects=old_defects)
        if existing:
            notes += gate.reconcile_regeneration(specs)
            merged = {s.id: s for s in gate.specs}
            for spec in specs:
                merged[spec.id] = spec
            gate.specs = list(merged.values())
        else:
            gate.specs = specs
        gate.defects += [d for d in defects if not d.finding_key or d.finding_key not in seen_findings]
        for spec in gate.specs:
            self.save_spec(spec)
        self.save_defects(gate.defects)
        return gate.specs, gate.defects, notes

    def _merge_finding_defects(self, model: AppModel,
                               defects: list[DefectCandidate]) -> list[DefectCandidate]:
        """§4.3.5: exploration findings feed the defect queue that must be
        cleared before spec review opens. Findings already adjudicated in a
        previous exploration keep their decision (no duplicate ID, no re-lock)."""
        existing = self.load_defects()
        known_keys = {d.finding_key for d in [*existing, *defects] if d.finding_key}
        known_titles = {(d.source, d.title) for d in defects}
        seq = _next_defect_seq([*existing, *defects])
        for node in model.nodes:
            for finding in node.invariant_findings:
                candidate = DefectCandidate.from_finding(finding, seq)
                duplicate = (candidate.finding_key is not None
                             and candidate.finding_key in known_keys) \
                    or (candidate.source, candidate.title) in known_titles
                if duplicate:
                    continue
                if candidate.finding_key:
                    known_keys.add(candidate.finding_key)
                known_titles.add((candidate.source, candidate.title))
                defects.append(candidate)
                seq += 1
        return defects

    async def run_codegen(self, config: WebprobeConfig,
                          spec_ids: list[str] | None = None) -> list[Path]:
        model = self.load_model()
        if model is None:
            raise RuntimeError("AppModel 不存在")
        conftest = self.tests_dir / "conftest.py"
        conftest_code = render_conftest(config.target.roles)
        conftest.write_text(conftest_code, encoding="utf-8")
        (self.tests_dir / ".auth").mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        expected: set[Path] = set()
        for spec in self.load_specs():
            if spec.status not in ("approved", "active"):
                continue
            if spec_ids and spec.id not in spec_ids:
                continue
            rel = f"{feature_dir(spec.id)}/test_{spec.id.lower()}.py"
            path = self.tests_dir / feature_dir(spec.id) / f"test_{spec.id.lower()}.py"
            expected.add(path.resolve())
            if path.exists() and not is_stale(self.tests_dir, spec, model, rel) and not spec_ids:
                continue
            code = await generate_test(config.model, spec, model, conftest_code,
                                       base_url=config.target.base_url)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(code, encoding="utf-8")
            write_lock(self.tests_dir, spec, model, rel)
            spec.code_file = str(path)
            self.save_spec(spec)
            written.append(path)
        # a deleted or demoted spec must not leave its generated test behind:
        # stale files would keep running in pytest and in the CI gate
        if not spec_ids:
            self._remove_stale_tests(expected)
        return written

    def _remove_stale_tests(self, expected: set[Path]) -> None:
        lock_path = self.tests_dir / "_generated.lock"
        lock = json.loads(lock_path.read_text()) if lock_path.exists() else {}
        removed = False
        for path in self.tests_dir.rglob("test_*.py"):
            if path.resolve() in expected:
                continue
            path.unlink()
            rel = path.relative_to(self.tests_dir).as_posix()
            if lock.pop(rel, None) is not None:
                removed = True
        if removed or lock_path.exists():
            lock_path.write_text(json.dumps(lock, indent=2, ensure_ascii=False), encoding="utf-8")

    def run_execute(self, config: WebprobeConfig, run_id: str | None = None,
                    markers: str = "not destructive",
                    paths: list[Path] | None = None) -> RunResult:
        from .execute.runner import run_suite

        run_id = run_id or f"run_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}"
        run_dir = self.runs_dir / run_id
        env_invariants = self.root / "config" / "invariants.yaml"
        import os

        os.environ.setdefault("WEBPROBE_INVARIANTS", str(env_invariants))
        result = run_suite(self.tests_dir, run_dir, config.target.base_url,
                           markers=markers, paths=paths,
                           read_only=config.target.read_only,
                           read_only_exempt_paths=config.danger.read_only_exempt_paths)
        result.run_id = run_id
        (run_dir / "run_result.json").write_text(
            json.dumps(result.model_dump(), indent=2, ensure_ascii=False), encoding="utf-8")
        return result

    def run_triage(self, run: RunResult, diff: ModelDiff | None = None) -> tuple[list[TriageVerdict], list[HealPatch]]:
        """Dedup → heuristic classification → spec transitions. Healing is
        separate (needs a re-run to verify)."""
        verdicts: list[TriageVerdict] = []
        specs = {s.id: s for s in self.load_specs()}
        model = self.load_model()
        failures = [
            FailureRecord(
                spec_id=o.spec_id, test_node_id=o.test_node_id,
                outcome="flaky" if o.outcome == "flaky" else "failed",
                attempts=len(o.attempts), attempt_outcomes=o.attempts,
                message=o.message, invariant_violations=o.invariant_violations,
            )
            for o in run.outcomes if o.outcome in ("failed", "flaky")
        ]
        gate = self.gate()
        for _key, group in group_failures(failures).items():
            head = group[0]
            spec = specs.get(head.spec_id)
            verdict = classify(head, spec, diff=diff, new_model=model)
            verdict.dedup_key = _key
            verdict.affected_spec_ids = [f.spec_id for f in group]
            verdicts.append(verdict)
            # A frozen known-issue baseline that now fails means the bug was
            # fixed: send it back for review. An ordinary observed expectation
            # that a reviewer explicitly filled must NOT be silently demoted —
            # otherwise a real regression disappears from the CI gate on the
            # very next run.
            if verdict.category == "expectation_was_wrong" and spec is not None \
                    and spec.has_frozen_assertions():
                try:
                    gate.mark_needs_review(spec.id, f"expectation_was_wrong: {verdict.root_cause[:80]}")
                except Exception:  # noqa: BLE001
                    pass
        self.save_gate_state(gate)
        return verdicts, []

    def run_heal(self, verdicts: list[TriageVerdict]) -> list[HealPatch]:
        """§7.3: heal selector_drift verdicts — every spec in the dedup group
        shares the root cause, so every affected test gets the patch. Rerun
        verifies the fix; still-failing heals escalate to real_bug."""
        healer = Healer()
        model = self.load_model()
        patches: list[HealPatch] = []
        all_specs = {s.id: s for s in self.load_specs()}
        for verdict in verdicts:
            if not verdict.healable or verdict.category != "selector_drift":
                continue
            spec_ids = verdict.affected_spec_ids or [verdict.failure.spec_id]
            for spec_id in spec_ids:
                spec = all_specs.get(spec_id)
                if spec is None or spec.code_file is None:
                    continue
                element_refs = {a.target for a in spec.assertions} | {s.element for s in spec.steps}
                for ref in element_refs:
                    if not ref or "." not in ref:
                        continue
                    change = healer.find_change_for(_diff_for_heal(model, verdict), ref)
                    if change is None:
                        continue
                    try:
                        patch = healer.propose(Path(spec.code_file), change, spec.id)
                        healer.apply(patch)
                        patches.append(patch)
                    except Exception:  # noqa: BLE001 — HealError and friends
                        import os as _os

                        if _os.environ.get("WEBPROBE_DEBUG"):
                            import traceback

                            traceback.print_exc()
                        continue
        return patches

    def build_and_save_report(self, run: RunResult, verdicts: list[TriageVerdict],
                              diff: ModelDiff | None = None,
                              previous: Report | None = None) -> Report:
        report = build_report(
            run=run, specs=self.load_specs(), defects=self.load_defects(),
            model=self.load_model() or AppModel(), verdicts=verdicts,
            diff=diff, previous=previous, requirement_ids=self.requirement_ids(),
        )
        run_dir = self.runs_dir / run.run_id
        write_report(report, run_dir)
        return report

    def latest_report(self) -> Report | None:
        import json

        runs = sorted(self.runs_dir.glob("*/report.json"))
        if not runs:
            return None
        return Report(**json.loads(runs[-1].read_text(encoding="utf-8")))


def _next_defect_seq(defects: list[DefectCandidate]) -> int:
    """Highest existing DEF number + 1, so re-planning never reuses an ID."""
    nums = [int(m.group(1)) for d in defects
            if (m := re.fullmatch(r"DEF-(\d+)", d.id))]
    return max(nums, default=0) + 1


def _diff_for_heal(model: AppModel | None, verdict: TriageVerdict) -> ModelDiff:
    """Reconstruct a one-entry ModelDiff for the healer from the verdict."""
    import re as _re

    from .schemas import SelectorChange

    for evidence in verdict.evidence:
        if evidence.kind != "app_model_diff":
            continue
        match = _re.search(r"([A-Za-z0-9_.]+)\s+[^:]*:?\s*(\w+:\S+)\s+→\s+(\w+:\S+)",
                           evidence.detail)
        if match:
            ref, old, new = match.group(1), match.group(2), match.group(3)
            node_id, _, element_id = ref.partition(".")
            return ModelDiff(selector_changes=[SelectorChange(
                node_id=node_id, element_id=element_id,
                old_best=old.strip(), new_best=new.strip())])
    return ModelDiff()
