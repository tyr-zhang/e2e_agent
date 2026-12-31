"""Heal proposals: selector fixes that wait for a human (product design §7.3).

Triage may find that a selector drifted. The healer can compute the one-line
locator change, but nothing is written to a test file until a reviewer accepts
it. Proposals are stored per suite under heal/proposals.yaml, and each
proposal's id is its position in that file (HP-001, HP-002, …).

Accepting applies the locator change and nothing else. The suite has to be run
again before the fix is trusted, so accepting does not mark the case verified.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from .project import _diff_for_heal
from .schemas import HealPatch, TriageVerdict
from .schemas.app_model import AppModel
from .triage.healer import Healer, HealError


class ProposalError(RuntimeError):
    """A decision that cannot be applied, e.g. accepting a rejected proposal."""


def _key(p: HealPatch) -> tuple[str, str, str]:
    return (p.test_file, p.old_locator, p.new_locator)


def store_path(suite_dir: Path) -> Path:
    return suite_dir / "heal" / "proposals.yaml"


def load(path: Path) -> list[HealPatch]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    return [HealPatch(**item) for item in raw]


def save(path: Path, patches: list[HealPatch]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump([p.model_dump() for p in patches],
                                   allow_unicode=True, sort_keys=False), encoding="utf-8")


def propose(verdicts: list[TriageVerdict], model: AppModel | None,
            specs_by_id: dict, healer: Healer | None = None) -> tuple[list[HealPatch], list[str]]:
    """Compute proposals without touching any file. Returns (patches, skipped notes)."""
    healer = healer or Healer()
    patches: list[HealPatch] = []
    skipped: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for verdict in verdicts:
        if not verdict.healable or verdict.category != "selector_drift":
            continue
        diff = _diff_for_heal(model, verdict)
        for spec_id in verdict.affected_spec_ids or [verdict.failure.spec_id]:
            spec = specs_by_id.get(spec_id)
            if spec is None or spec.code_file is None:
                skipped.append(f"{spec_id}: 没有对应的测试文件")
                continue
            refs = {a.target for a in spec.assertions} | {s.element for s in spec.steps}
            for ref in sorted(r for r in refs if r and "." in r):
                change = healer.find_change_for(diff, ref)
                if change is None:
                    continue
                try:
                    patch = healer.propose(Path(spec.code_file), change, spec.id)
                except HealError as exc:
                    skipped.append(f"{spec_id} {ref}: {exc}")
                    continue
                if _key(patch) in seen:
                    continue
                seen.add(_key(patch))
                patches.append(patch)
    return patches, skipped


def merge(existing: list[HealPatch], fresh: list[HealPatch]) -> list[HealPatch]:
    """Keep every decided proposal (history); replace undecided ones with the
    fresh set, skipping anything already decided for the same change."""
    decided = [p for p in existing if p.status != "proposed"]
    decided_keys = {_key(p) for p in decided}
    new = [p for p in fresh if _key(p) not in decided_keys]
    return decided + new


def proposal_id(index: int) -> str:
    return f"HP-{index + 1:03d}"


def find(patches: list[HealPatch], pid: str) -> tuple[int, HealPatch]:
    for i, p in enumerate(patches):
        if proposal_id(i) == pid:
            return i, p
    raise KeyError(pid)


def accept(patches: list[HealPatch], pid: str, healer: Healer | None = None) -> list[HealPatch]:
    healer = healer or Healer()
    _, patch = find(patches, pid)
    if patch.status != "proposed":
        raise ProposalError(f"{pid} 已经是 {patch.status}，不能再次决定")
    try:
        healer.apply(patch)
    except HealError as exc:
        raise ProposalError(f"无法应用 {pid}：{exc}（测试文件可能已被修改）") from exc
    patch.status = "applied"
    patch.applied = True
    return patches


def reject(patches: list[HealPatch], pid: str, reason: str) -> list[HealPatch]:
    if not reason.strip():
        raise ProposalError("拒绝须附理由")
    _, patch = find(patches, pid)
    if patch.status != "proposed":
        raise ProposalError(f"{pid} 已经是 {patch.status}，不能再次决定")
    patch.status = "rejected"
    patch.reason = reason.strip()
    return patches
