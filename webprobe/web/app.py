"""WebProbe management API + static UI, rooted at a workspace.

Hierarchy: project → site (environments) → suite (案例集). Every 案例集 is a
webprobe Project, so the review gate, codegen and runner are the same code the
CLI uses. Gate violations map to 409, bad input to 400, unknown ids to 404.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from webprobe import heal
from webprobe.compare import compare
from webprobe.jobs import JobManager, cancel_job, reconcile, start_explore, start_run
from webprobe.review.gate import GateError
from webprobe.schemas import RunResult
from webprobe.suggest import accept_suggestions
from webprobe.workspace import InvalidInput, NotFound, Workspace

STATIC_DIR = Path(__file__).parent / "static"
PRIORITIES = {"P0", "P1", "P2"}
RISKS = {"green", "yellow", "red"}
SPEC_ID_RE = r"^[A-Za-z0-9_-]{1,64}$"


# ------------------------------------------------------------------ bodies

class ProjectIn(BaseModel):
    name: str


class RoleIn(BaseModel):
    name: str
    username: str = ""
    password_env: str
    landing: str = "/"


class SiteIn(BaseModel):
    name: str
    base_url: str
    roles: list[RoleIn] = Field(default_factory=list)


class SitePatch(BaseModel):
    name: str | None = None
    base_url: str | None = None
    roles: list[RoleIn] | None = None


class EnvironmentIn(BaseModel):
    name: str
    base_url: str
    read_only: bool = False


class SuiteIn(BaseModel):
    name: str
    instructions: str


class SuitePatch(BaseModel):
    name: str | None = None
    instructions: str | None = None


class CasePatch(BaseModel):
    title: str | None = None
    priority: str | None = None
    risk: str | None = None


class EnvRunBody(BaseModel):
    environment: str | None = None


class ByBody(BaseModel):
    by: str = "reviewer"


class RejectBody(BaseModel):
    reason: str


class FillBody(BaseModel):
    expect: str
    by: str = "reviewer"


class ResolveBody(BaseModel):
    action: str  # confirm | wont-fix | false-positive
    reason: str = ""
    by: str = "reviewer"


# --------------------------------------------------------------------- app

def create_app(workspace_root: Path) -> FastAPI:
    ws = Workspace(workspace_root)
    jobs = JobManager()
    app = FastAPI(title="WebProbe", docs_url=None, redoc_url=None)
    app.state.workspace = ws

    @app.exception_handler(GateError)
    async def _gate(_, exc: GateError):  # noqa: ANN001
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(heal.ProposalError)
    async def _proposal(_, exc: heal.ProposalError):  # noqa: ANN001
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(InvalidInput)
    async def _invalid(_, exc: InvalidInput):  # noqa: ANN001
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(NotFound)
    async def _missing(_, exc: NotFound):  # noqa: ANN001
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(RuntimeError)
    async def _busy(_, exc: RuntimeError):  # noqa: ANN001
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    # ------------------------------------------------------------ projects

    @app.get("/api/projects")
    def list_projects():
        return ws.list_projects()

    @app.post("/api/projects", status_code=201)
    def create_project(body: ProjectIn):
        return ws.create_project(body.name)

    @app.get("/api/projects/{pid}")
    def get_project(pid: str):
        return ws.get_project(pid)

    @app.delete("/api/projects/{pid}", status_code=204)
    def delete_project(pid: str):
        ws.delete_project(pid)

    # --------------------------------------------------------------- sites

    @app.get("/api/projects/{pid}/sites")
    def list_sites(pid: str):
        return ws.list_sites(pid)

    @app.post("/api/projects/{pid}/sites", status_code=201)
    def create_site(pid: str, body: SiteIn):
        return ws.create_site(pid, body.name, body.base_url,
                              [r.model_dump() for r in body.roles])

    @app.get("/api/projects/{pid}/sites/{sid}")
    def get_site(pid: str, sid: str):
        return ws.get_site(pid, sid)

    @app.patch("/api/projects/{pid}/sites/{sid}")
    def update_site(pid: str, sid: str, body: SitePatch):
        roles = None if body.roles is None else [r.model_dump() for r in body.roles]
        return ws.update_site(pid, sid, name=body.name, base_url=body.base_url, roles=roles)

    @app.delete("/api/projects/{pid}/sites/{sid}", status_code=204)
    def delete_site(pid: str, sid: str):
        ws.delete_site(pid, sid)

    # --------------------------------------------------------- environments

    @app.get("/api/projects/{pid}/sites/{sid}/environments")
    def list_environments(pid: str, sid: str):
        return ws.environments(pid, sid)

    @app.post("/api/projects/{pid}/sites/{sid}/environments", status_code=201)
    def add_environment(pid: str, sid: str, body: EnvironmentIn):
        return ws.add_environment(pid, sid, body.name, body.base_url, body.read_only)

    @app.delete("/api/projects/{pid}/sites/{sid}/environments/{env}", status_code=204)
    def delete_environment(pid: str, sid: str, env: str):
        ws.delete_environment(pid, sid, env)

    # -------------------------------------------------------------- suites

    @app.get("/api/projects/{pid}/sites/{sid}/suites")
    def list_suites(pid: str, sid: str):
        return [reconcile(ws, jobs, pid, sid, s["id"]) for s in ws.list_suites(pid, sid)]

    @app.post("/api/projects/{pid}/sites/{sid}/suites", status_code=201)
    def create_suite(pid: str, sid: str, body: SuiteIn):
        return ws.create_suite(pid, sid, body.name, body.instructions)

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}")
    def get_suite(pid: str, sid: str, suid: str):
        meta = reconcile(ws, jobs, pid, sid, suid)
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        return {
            **meta,
            "site": ws.get_site(pid, sid),
            "environments": ws.environments(pid, sid),
            "model": _model_summary(proj),
            "review_quality": gate.review_quality(),
            "lanes": {k: len(v) for k, v in gate.lanes().items()},
            "defects_pending": len(gate.defects_pending()),
            "coverage": gate.coverage(proj.requirement_ids()),
            "cases_by_status": _count([s.status for s in gate.specs]),
            "latest_run": _latest_run(proj),
        }

    @app.patch("/api/projects/{pid}/sites/{sid}/suites/{suid}")
    def update_suite(pid: str, sid: str, suid: str, body: SuitePatch):
        return ws.update_suite(pid, sid, suid, name=body.name, instructions=body.instructions)

    @app.delete("/api/projects/{pid}/sites/{sid}/suites/{suid}", status_code=204)
    def delete_suite(pid: str, sid: str, suid: str):
        ws.delete_suite(pid, sid, suid)

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/explore", status_code=202)
    def explore(pid: str, sid: str, suid: str, body: EnvRunBody | None = None):
        return start_explore(ws, jobs, pid, sid, suid, body.environment if body else None)

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/run", status_code=202)
    def run(pid: str, sid: str, suid: str, body: EnvRunBody | None = None):
        return start_run(ws, jobs, pid, sid, suid, body.environment if body else None)

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/cancel", status_code=202)
    def cancel(pid: str, sid: str, suid: str):
        cancel_job(ws, jobs, pid, sid, suid)
        return ws.get_suite(pid, sid, suid)

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/events")
    def events(pid: str, sid: str, suid: str, limit: int = 200):
        return ws.read_events(pid, sid, suid, limit=min(max(limit, 1), 1000))

    # --------------------------------------------------------------- cases

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases")
    def list_cases(pid: str, sid: str, suid: str, status: str | None = None,
                   lane: str | None = None):
        proj = ws.suite_project(pid, sid, suid)
        out = []
        for spec in proj.load_specs():
            if status and spec.status != status:
                continue
            if lane and spec.lane() != lane:
                continue
            out.append(_case_summary(spec))
        return out

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/batch-approve")
    def batch_approve(pid: str, sid: str, suid: str, body: ByBody):
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        _require_defects_clear(gate)
        lane_a = [s["id"] for s in gate.lanes()["A"]]
        if not lane_a:
            return {"approved": [], "detail": "泳道 A 为空"}
        gate.batch_approve(lane_a, body.by)
        proj.save_gate_state(gate)
        return {"approved": lane_a}

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}")
    def get_case(pid: str, sid: str, suid: str, cid: str):
        return _find_spec(ws.suite_project(pid, sid, suid), cid).model_dump()

    @app.patch("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}")
    def patch_case(pid: str, sid: str, suid: str, cid: str, body: CasePatch):
        proj = ws.suite_project(pid, sid, suid)
        _find_spec(proj, cid)  # 404 for unknown ids
        gate = proj.gate()
        spec = gate.spec(cid)
        if body.title is not None:
            if not body.title.strip():
                raise InvalidInput("用例标题不能为空")
            spec.title = body.title.strip()
        if body.priority is not None:
            if body.priority not in PRIORITIES:
                raise InvalidInput("优先级须为 P0 / P1 / P2")
            spec.priority = body.priority
        if body.risk is not None:
            if body.risk not in RISKS:
                raise InvalidInput("风险须为 green / yellow / red")
            spec.risk = body.risk
        spec.refresh_semantic_hash()
        proj.save_gate_state(gate)
        return spec.model_dump()

    @app.delete("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}", status_code=204)
    def delete_case(pid: str, sid: str, suid: str, cid: str):
        proj = ws.suite_project(pid, sid, suid)
        _find_spec(proj, cid)
        proj.spec_path(cid).unlink()
        gate = proj.gate()
        gate.specs = [s for s in gate.specs if s.id != cid]
        proj.save_gate_state(gate)

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}/approve")
    def approve(pid: str, sid: str, suid: str, cid: str, body: ByBody):
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        _require_defects_clear(gate)
        spec = gate.approve(cid, body.by)
        proj.save_gate_state(gate)
        return spec.model_dump()

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}/reject")
    def reject(pid: str, sid: str, suid: str, cid: str, body: RejectBody):
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        spec = gate.reject(cid, body.reason)
        proj.save_gate_state(gate)
        return spec.model_dump()

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}/raise-defect")
    def raise_defect(pid: str, sid: str, suid: str, cid: str, body: RejectBody):
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        defect = gate.raise_defect(cid, body.reason)
        proj.save_gate_state(gate)
        return defect.model_dump()

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}/assertions/{aid}/fill")
    def fill(pid: str, sid: str, suid: str, cid: str, aid: str, body: FillBody):
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        spec = gate.fill_expectation(cid, aid, body.expect, body.by)
        proj.save_gate_state(gate)
        return spec.model_dump()

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/cases/{cid}"
              "/assertions/{aid}/accept-suggestion")
    def accept_suggestion(pid: str, sid: str, suid: str, cid: str, aid: str, body: ByBody):
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        _find_spec(proj, cid)
        accepted = accept_suggestions(gate, cid, body.by)
        if not accepted:
            raise GateError("该用例没有待确认的期望值建议")
        proj.save_gate_state(gate)
        return {"accepted": accepted, "spec": gate.spec(cid).model_dump()}

    # ------------------------------------------------------------- defects

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/defects")
    def defects(pid: str, sid: str, suid: str):
        return [d.model_dump() for d in ws.suite_project(pid, sid, suid).load_defects()]

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/defects/{did}/resolve")
    def resolve(pid: str, sid: str, suid: str, did: str, body: ResolveBody):
        proj = ws.suite_project(pid, sid, suid)
        gate = proj.gate()
        defect = gate.resolve_defect(did, body.action, body.reason, body.by)
        proj.save_gate_state(gate)
        return defect.model_dump()

    # ---------------------------------------------------------- self-heal

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/heal")
    def list_heal(pid: str, sid: str, suid: str):
        store = heal.store_path(ws.suite_dir(pid, sid, suid))
        return [{"id": heal.proposal_id(i), **p.model_dump()}
                for i, p in enumerate(heal.load(store))]

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/heal/{hid}/accept")
    def accept_heal(pid: str, sid: str, suid: str, hid: str, body: ByBody):
        store = heal.store_path(ws.suite_dir(pid, sid, suid))
        patches = heal.load(store)
        _heal_lookup(patches, hid)
        heal.save(store, heal.accept(patches, hid))
        return {"id": hid, **heal.find(patches, hid)[1].model_dump()}

    @app.post("/api/projects/{pid}/sites/{sid}/suites/{suid}/heal/{hid}/reject")
    def reject_heal(pid: str, sid: str, suid: str, hid: str, body: RejectBody):
        store = heal.store_path(ws.suite_dir(pid, sid, suid))
        patches = heal.load(store)
        _heal_lookup(patches, hid)
        heal.save(store, heal.reject(patches, hid, body.reason))
        return {"id": hid, **heal.find(patches, hid)[1].model_dump()}

    # ---------------------------------------------------------------- runs

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/runs")
    def runs(pid: str, sid: str, suid: str):
        proj = ws.suite_project(pid, sid, suid)
        out = []
        for run_dir in sorted(proj.runs_dir.glob("run_*"), reverse=True):
            if not run_dir.is_dir():
                continue
            entry: dict[str, Any] = {"run_id": run_dir.name,
                                     "has_report": (run_dir / "report.json").exists()}
            result = _load_result(run_dir)
            if result is not None:
                entry.update(passed=result.passed, failed=result.failed,
                             flaky=result.flaky, total=len(result.outcomes),
                             duration_s=result.duration_s,
                             interrupted=result.interrupted)
            out.append(entry)
        return out

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/runs/{rid}")
    def run_detail(pid: str, sid: str, suid: str, rid: str):
        result = _load_result(_run_dir(ws, pid, sid, suid, rid))
        if result is None:
            raise HTTPException(404, "run_result.json 缺失")
        return result.model_dump()

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/runs/{rid}/report")
    def run_report(pid: str, sid: str, suid: str, rid: str):
        path = _run_dir(ws, pid, sid, suid, rid) / "report.json"
        if not path.exists():
            raise HTTPException(404, "report.json 缺失")
        return json.loads(path.read_text(encoding="utf-8"))

    @app.get("/api/projects/{pid}/sites/{sid}/suites/{suid}/runs/{rid}/compare")
    def run_compare(pid: str, sid: str, suid: str, rid: str, against: str | None = None):
        proj = ws.suite_project(pid, sid, suid)
        current = _load_result(_run_dir(ws, pid, sid, suid, rid))
        if current is None:
            raise NotFound("run_result.json 缺失")
        if against is None:
            # default baseline: the closest earlier run that has results
            earlier = [d for d in sorted(proj.runs_dir.glob("run_*")) if d.name < rid]
            baseline = next((r for d in reversed(earlier)
                             if (r := _load_result(d)) is not None), None)
        else:
            baseline = _load_result(_run_dir(ws, pid, sid, suid, against))
            if baseline is None:
                raise NotFound("基线运行缺少 run_result.json")
        return compare(current, baseline).as_dict()

    # ------------------------------------------------------------- static

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    return app


# ------------------------------------------------------------------ helpers

def _count(items: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        out[item] = out.get(item, 0) + 1
    return out


def _case_summary(spec) -> dict[str, Any]:  # noqa: ANN001
    return {
        **spec.review_summary(),
        "title": spec.title, "priority": spec.priority, "risk": spec.risk,
        "requirements": spec.requirements, "steps": len(spec.steps),
        "assertions": len(spec.assertions),
        "suggestions_pending": sum(1 for a in spec.unfilled_observed() if a.suggested_expect),
        "code_file": spec.code_file,
    }


def _heal_lookup(patches, hid: str) -> None:  # noqa: ANN001
    try:
        heal.find(patches, hid)
    except KeyError as exc:
        raise NotFound(f"自愈提案不存在: {hid}") from exc


def _find_spec(proj, cid: str):  # noqa: ANN001
    if not re.match(SPEC_ID_RE, cid):
        raise NotFound(f"无效的用例 ID: {cid}")
    spec = next((s for s in proj.load_specs() if s.id == cid), None)
    if spec is None:
        raise NotFound(f"用例不存在: {cid}")
    return spec


def _require_defects_clear(gate) -> None:  # noqa: ANN001
    pending = gate.defects_pending()
    if pending:
        raise GateError(f"缺陷队列未清空（{len(pending)} 条），用例评审锁定。请先裁决缺陷")


def _model_summary(proj) -> dict[str, Any] | None:  # noqa: ANN001
    model = proj.load_model()
    if model is None:
        return None
    return {"nodes": len(model.nodes), "generated_at": model.generated_at,
            "stats": model.stats}


def _latest_run(proj) -> dict[str, Any] | None:  # noqa: ANN001
    for run_dir in sorted(proj.runs_dir.glob("run_*"), reverse=True):
        result = _load_result(run_dir)
        if result is not None:
            return {"run_id": run_dir.name, "passed": result.passed,
                    "failed": result.failed, "flaky": result.flaky,
                    "total": len(result.outcomes)}
    return None


def _load_result(run_dir: Path) -> RunResult | None:
    path = run_dir / "run_result.json"
    if not path.exists():
        return None
    return RunResult.model_validate_json(path.read_text(encoding="utf-8"))


def _run_dir(ws: Workspace, pid: str, sid: str, suid: str, rid: str) -> Path:
    if not re.match(r"^run_[0-9_]+$", rid):
        raise NotFound(f"无效的运行 ID: {rid}")
    path = ws.suite_project(pid, sid, suid).runs_dir / rid
    if not path.is_dir():
        raise NotFound(f"运行不存在: {rid}")
    return path
