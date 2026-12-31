"""Run comparison classifies each case by what a reviewer would act on."""

from webprobe.compare import compare
from webprobe.schemas import RunResult
from webprobe.schemas import TestOutcome as Outcome


def _run(run_id: str, **outcomes: str) -> RunResult:
    return RunResult(run_id=run_id, outcomes=[
        Outcome(spec_id=k.replace("_", "-").upper(), outcome=v) for k, v in outcomes.items()])


def test_no_baseline_means_everything_is_added_nothing_else():
    cur = _run("r2", a_1="passed", b_1="failed")
    c = compare(cur, None)
    assert c.baseline_run is None
    assert c.regressed == [] and c.fixed == [] and c.added == []


def test_classification_covers_all_transitions():
    before = _run("r1", keep_ok="passed", broke="passed", healed="failed",
                  still="failed", gone="passed")
    after = _run("r2", keep_ok="passed", broke="failed", healed="passed",
                 still="failed", newcase="passed")
    c = compare(after, before)
    assert c.regressed == ["BROKE"]
    assert c.fixed == ["HEALED"]
    assert c.still_failing == ["STILL"]
    assert c.added == ["NEWCASE"]
    assert c.removed == ["GONE"]
    assert "KEEP-OK" not in c.regressed + c.fixed + c.still_failing


def test_flaky_counts_as_failing_for_regression():
    before = _run("r1", x_1="passed")
    after = _run("r2", x_1="flaky")
    assert compare(after, before).regressed == ["X-1"]


def test_api_compare_endpoint_uses_previous_run(tmp_path):
    """Default baseline is the closest earlier run that has results."""
    import json

    from fastapi.testclient import TestClient

    from webprobe.web import create_app
    from webprobe.workspace import Workspace

    root = tmp_path / "ws"
    ws = Workspace(root)
    p = ws.create_project("p")["id"]
    s = ws.create_site(p, "s", "http://127.0.0.1:9000")["id"]
    su = ws.create_suite(p, s, "c", "测试")["id"]
    runs = ws.suite_project(p, s, su).runs_dir
    for rid, outcome in (("run_20260101_000000", "passed"), ("run_20260102_000000", "failed")):
        d = runs / rid
        d.mkdir(parents=True)
        result = RunResult(run_id=rid, outcomes=[Outcome(spec_id="CASE-1", outcome=outcome)])
        (d / "run_result.json").write_text(json.dumps(result.model_dump()), encoding="utf-8")

    client = TestClient(create_app(root))
    url = f"/api/projects/{p}/sites/{s}/suites/{su}/runs/run_20260102_000000/compare"
    body = client.get(url).json()
    assert body["baseline_run"] == "run_20260101_000000"
    assert body["regressed"] == ["CASE-1"]
