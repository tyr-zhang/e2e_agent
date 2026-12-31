"""Coverage ledger (design §9): keyed by target × screen × dimension.

No record means untested — never passed. Passed requires a non-observation-only basis.
"""

from __future__ import annotations

import time
from typing import Any

from ..models import BasisType, CoverageResult, Dimension
from ..storage import Store


class CoverageLedger:
    def __init__(self, store: Store):
        self.store = store

    async def record(
        self, task_id: int, target_id: int, screen_id: int, dimension: Dimension | str,
        result: CoverageResult | str, basis_type: BasisType | str = "",
        basis_ref: str = "", reason: str = "",
    ) -> bool:
        dim = str(dimension)
        res = str(result)
        bt = str(basis_type)
        if res == str(CoverageResult.PASSED) and bt == str(BasisType.OBSERVATION_ONLY):
            return False
        if res in (str(CoverageResult.NOT_APPLICABLE), str(CoverageResult.BLOCKED)) and not reason:
            return False
        now = time.time()
        await self.store.execute(
            "INSERT INTO coverage(task_id, target_id, screen_id, dimension, result, basis_type,"
            " basis_ref, reason, updated_at) VALUES(?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(task_id, target_id, screen_id, dimension) DO UPDATE SET"
            " result=excluded.result, basis_type=excluded.basis_type, basis_ref=excluded.basis_ref,"
            " reason=excluded.reason, updated_at=excluded.updated_at",
            (task_id, target_id, screen_id, dim, res, bt, basis_ref, reason, now),
        )
        await self.store.execute(
            "INSERT INTO coverage_history(task_id, target_id, screen_id, dimension, result,"
            " basis_type, basis_ref, reason, time) VALUES(?,?,?,?,?,?,?,?,?)",
            (task_id, target_id, screen_id, dim, res, bt, basis_ref, reason, now),
        )
        return True

    def entries(self, task_id: int) -> list[dict[str, Any]]:
        return self.store.query("SELECT * FROM coverage WHERE task_id=? ORDER BY screen_id, dimension",
                                (task_id,))

    def mark_incomplete(self, task_id: int, incomplete: bool = True) -> None:
        # stored synchronously on task row via direct sqlite call is avoided;
        # callers use TaskManager for the async update.
        self._incomplete = incomplete

    def summary(self, task_id: int, target_id: int) -> dict[str, Any]:
        known = self.store.query("SELECT id, route_template FROM screens WHERE target_id=? ORDER BY id",
                                 (target_id,))
        entries = self.entries(task_id)
        by_screen: dict[int, list[dict[str, Any]]] = {}
        for e in entries:
            if e["target_id"] == target_id:
                by_screen.setdefault(int(e["screen_id"]), []).append(e)
        known_ids = {int(s["id"]) for s in known}
        reached = len({int(e["screen_id"]) for e in entries
                       if e["target_id"] == target_id} & known_ids)
        verified = sum(
            1 for sid in known_ids
            if any(e["result"] in ("passed", "failed") for e in by_screen.get(sid, []))
        )
        dims: dict[str, int] = {}
        for dim in Dimension:
            dims[str(dim)] = sum(
                1 for sid in known_ids
                if any(e["dimension"] == str(dim) for e in by_screen.get(sid, []))
            )
        assertions = sum(
            1 for e in entries if e["result"] in ("passed", "failed")
            and e["basis_type"] not in ("", "observation_only")
        )
        task = self.store.one("SELECT coverage_complete FROM tasks WHERE id=?", (task_id,))
        gaps = [
            {
                "screen_id": int(s["id"]), "route_template": s["route_template"],
                "missing": [str(d) for d in Dimension
                            if not any(e["dimension"] == str(d) for e in by_screen.get(int(s["id"]), []))],
            }
            for s in known
        ]
        return {
            "known_screens": len(known),
            "reach": reached / len(known) if known else 0.0,
            "verified": verified / len(known) if known else 0.0,
            "dimensions": {k: v / len(known) if known else 0.0 for k, v in dims.items()},
            "assertion_density": assertions / max(1, len(by_screen)),
            "complete": bool(task["coverage_complete"]) if task else True,
            "gaps": gaps,
        }
