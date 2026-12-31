"""P0 kernel unit tests: identity, state machine, guard, coverage, evidence."""

from __future__ import annotations

import time

import pytest

from e2e_agent.agents import parse_json_object
from e2e_agent.evidence import DefectService, EvidenceStore
from e2e_agent.graph import (
    AppGraph,
    CoverageLedger,
    ExplorationGraph,
    element_key,
    screen_key,
    templatize,
)
from e2e_agent.llm import ProviderPool
from e2e_agent.models import (
    Action,
    BasisType,
    CoverageResult,
    DangerLevel,
    Dimension,
    EnvironmentLevel,
    EvidenceKind,
    EvidenceRole,
    GateDecision,
    Platform,
    StopReason,
    UINode,
    UISnapshot,
)
from e2e_agent.oracles import InvariantEngine
from e2e_agent.safety import Guard
from e2e_agent.storage import Store


def snap(route: str, elements=None, text="", logs=None, network=None) -> UISnapshot:
    els = elements or []
    tree = UINode(ref="root", role="root", children=[
        UINode(ref=e.get("ref", f"e{i}"), role=e.get("role", "button"),
               name=e.get("name", ""), stable_id=e.get("stable_id") or e.get("testid") or "")
        for i, e in enumerate(els)
    ])
    return UISnapshot(platform=Platform.WEB, route=route, tree=tree, elements=els,
                      raw_text=text, logs=logs or [], network=network or [])


def test_identity_is_program_computed():
    assert templatize("http://h/orders/8f3a-1234abcd") == "/orders/:id"
    assert screen_key("web", "/orders/:id", [{"role": "button"}]) == \
        screen_key("web", "/orders/:id", [{"role": "button"}])
    assert screen_key("web", "/orders/:id", [{"role": "button"}]) != \
        screen_key("web", "/orders/:id", [{"role": "link"}])
    assert element_key({"role": "button", "stable_id": "pay-btn"}, 0) == ("button:pay-btn", "high")
    assert element_key({"role": "button", "name": "订单 1001"}, 3) == ("button:订单 :num", "medium")
    assert element_key({"role": "button"}, 3) == ("button:#3", "low")


@pytest.mark.asyncio
async def test_anchor_validation_and_drift():
    store = Store(":memory:")
    app = AppGraph(store)
    tid = await app.ensure_target("demo", "web", "test", "http://demo", scope=["http://demo"])
    sid, drifted, refs = await app.ingest_snapshot(tid, snap(
        "http://demo/orders/1001", [{"ref": "e0", "role": "button", "stable_id": "pay-btn", "name": "确认支付"}]
    ))
    assert drifted is True
    assert app.validate_anchors({"screen_ids": [sid], "element_ids": [refs["e0"]["element_id"]]}) == []
    assert app.validate_anchors({"screen_ids": [99999]}) == ["screen 99999"]
    sid2, drifted2, _ = await app.ingest_snapshot(tid, snap("http://demo/orders/1002", [
        {"ref": "e0", "role": "button", "stable_id": "pay-btn", "name": "确认支付"},
        {"ref": "e1", "role": "link", "stable_id": "back", "name": "返回"},
    ]))
    # Different element sets → different screen state (design §4.1)
    assert sid2 != sid and drifted2 is True


@pytest.mark.asyncio
async def test_claim_lease_renew_and_fencing():
    store = Store(":memory:")
    app = AppGraph(store)
    exp = ExplorationGraph(store)
    cov = CoverageLedger(store)
    ev = EvidenceStore(store)
    pool = ProviderPool(store)
    from e2e_agent.engine import TaskManager
    mgr = TaskManager(store, app, exp, cov, ev, DefectService(store, ev), pool)
    tid = await app.ensure_target("demo", "web", "test", "http://demo")
    task = await mgr.create_task("验证首页", "desc", tid, goals=["首页可用"])
    iid = await mgr.issue_intent(task, {"summary": "检查首页", "type": "explore", "dimension": "smoke"})
    assert iid is not None
    tok = await mgr.claim(iid, "worker-1")
    assert tok and await mgr.renew(iid, tok, "worker-1")
    assert await mgr.claim(iid, "worker-2") is None
    store._db.execute("UPDATE intents SET lease_until=? WHERE id=?", (time.time() - 1, iid))
    store._db.commit()
    assert await mgr.sweep_leases(task) == 1
    tok2 = await mgr.claim(iid, "worker-2")
    assert tok2 and tok2 != tok
    assert not await mgr.finish_intent(iid, tok, StopReason.DONE)
    assert await mgr.finish_intent(iid, tok2, StopReason.DONE)
    assert mgr.intent(iid)["status"] == "done"


@pytest.mark.asyncio
async def test_guard_pipeline_and_closed_judge():
    store = Store(":memory:")
    g = Guard(store, 1, 1, EnvironmentLevel.TEST, ["http://demo"])
    assert g.closed_judge({"no_state_change": "yes", "funds": "no", "data_loss": "no",
                           "external_side_effect": "no", "credential_change": "no",
                           "recoverable": "yes", "in_scope": "yes", "within_constraints": "yes"}) == GateDecision.ALLOW
    assert g.closed_judge({"no_state_change": "no", "funds": "yes", "data_loss": "no",
                           "external_side_effect": "no", "credential_change": "no",
                           "recoverable": "yes", "in_scope": "yes", "within_constraints": "yes"}) == GateDecision.DENY
    assert g.closed_judge({}) == GateDecision.ESCALATE
    assert g.check_network("POST", "http://demo/api/payments")[0] == "red"
    dec, rule, _ = await g.decide(Action("tap", "pay"), DangerLevel.RED, "确认支付",
                                  "S1", "http://demo/orders/1001", 1, 1)
    assert dec == GateDecision.DENY
    dec, _, _ = await g.decide(Action("navigate", target="http://evil.example"),
                               DangerLevel.GREEN, "", "S1", "http://demo", 1, 2)
    assert dec == GateDecision.DENY


@pytest.mark.asyncio
async def test_coverage_honesty_and_evidence_levels():
    store = Store(":memory:")
    app = AppGraph(store)
    exp = ExplorationGraph(store)
    cov = CoverageLedger(store)
    ev = EvidenceStore(store)
    defects = DefectService(store, ev)
    tid = await app.ensure_target("demo", "web", "test", "http://demo")
    pool = ProviderPool(store)
    from e2e_agent.engine import TaskManager
    mgr = TaskManager(store, app, exp, cov, ev, defects, pool)
    task = await mgr.create_task("verify", "desc", tid)
    screen_id, _, _ = await app.ingest_snapshot(tid, snap("http://demo/"))
    assert not await cov.record(task, tid, screen_id, Dimension.SMOKE,
                                CoverageResult.PASSED, BasisType.OBSERVATION_ONLY)
    assert not await cov.record(task, tid, screen_id, Dimension.SMOKE, CoverageResult.BLOCKED)
    assert await cov.record(task, tid, screen_id, Dimension.SMOKE,
                            CoverageResult.PASSED, BasisType.INVARIANT, "clean")
    s = cov.summary(task, tid)
    assert s["reach"] == 1.0 and s["verified"] == 1.0
    eid = await ev.put(task, EvidenceKind.TREE, "undefined in total")
    did = await defects.report(
        task, 2, "阴性金额", "high", BasisType.INVARIANT, "negative_money", "总价为负",
        [{"evidence_id": eid, "role": EvidenceRole.PROOF, "quote": "undefined"}],
        [{"kind": "fill", "value": "-100"}],
    )
    assert defects.defect(did)["evidence_level"] == "L2"
    assert defects.defect(did)["verification_status"] == "unverified"
    with pytest.raises(ValueError):
        await defects.report(task, 2, "bad", "high", BasisType.INVARIANT, "x", "x",
                             [{"evidence_id": eid, "quote": "NOT PRESENT"}], [])
    assert await defects.verify_by_replay(did) is False


def test_invariant_engine_and_planner_json():
    inv = InvariantEngine()
    s = snap("http://demo/", text="订单总额: ¥-80.00",
             logs=[{"level": "error", "text": "TypeError"}],
             network=[{"method": "GET", "url": "http://demo/api", "status": 500}])
    hits = inv.check(s)
    assert {h["type"] for h in hits} == {"console_errors", "http_5xx", "negative_money"}
    assert parse_json_object('```json\n{"intents": []}\n```') == {"intents": []}
