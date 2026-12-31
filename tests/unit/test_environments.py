"""Environments: each target has its own address and read-only flag; read-only
blocks writes."""

from __future__ import annotations

import pytest
import yaml
from fastapi.testclient import TestClient

from webprobe.config import DangerRules
from webprobe.jobs import JobManager, start_run
from webprobe.web import create_app
from webprobe.workspace import InvalidInput, NotFound, Workspace

# ------------------------------------------------------------ read-only rules

def _rules(read_only: bool) -> DangerRules:
    rules = DangerRules.load(None)
    rules.read_only = read_only
    return rules


def test_read_only_blocks_every_unsafe_method_but_not_reads():
    rules = _rules(read_only=True)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        hit = rules.match_request(method, "https://shop.example.com/api/cart")
        assert hit and hit[0] == "red", method
        assert "read_only" in hit[1]
    assert rules.match_request("GET", "https://shop.example.com/") is None
    assert rules.match_request("HEAD", "https://shop.example.com/") is None


def test_writable_environment_is_unchanged():
    rules = _rules(read_only=False)
    assert rules.match_request("POST", "https://shop.example.com/api/cart") is None


def test_read_only_escalates_yellow_text_to_red():
    rules = _rules(read_only=True)
    rules.yellow_texts = ["保存"]
    hit = rules.match_text("保存草稿")
    assert hit and hit[0] == "red" and "read_only" in hit[1]
    # the same text in a writable environment stays yellow (allowed, recorded)
    assert _rules(read_only=False).match_text("保存草稿")[0] == "yellow"


def test_target_read_only_flag_reaches_danger_rules(tmp_path):
    from webprobe.config import WebprobeConfig

    ws = Workspace(tmp_path / "ws")
    p = ws.create_project("p")["id"]
    s = ws.create_site(p, "s", "http://127.0.0.1:9000")
    ws.add_environment(p, s["id"], "prod", "http://127.0.0.1:9001", read_only=True)
    suite = ws.create_suite(p, s["id"], "c", "测试")
    ws.set_suite_environment(p, s["id"], suite["id"], "prod")
    proj = ws.suite_project(p, s["id"], suite["id"])
    targets = yaml.safe_load((proj.root / "config" / "targets.yaml").read_text())
    assert targets["read_only"] is True
    assert targets["base_url"] == "http://127.0.0.1:9001"
    config = WebprobeConfig.load(proj.root)
    assert config.danger.read_only is True


# ---------------------------------------------------------------- environments

@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path / "ws")


@pytest.fixture
def site(ws):
    p = ws.create_project("p")["id"]
    s = ws.create_site(p, "s", "http://127.0.0.1:9000")
    return p, s["id"]


def test_environment_names_are_validated_and_unique(ws, site):
    pid, sid = site
    with pytest.raises(InvalidInput):
        ws.add_environment(pid, sid, "default", "http://127.0.0.1:9001")
    with pytest.raises(InvalidInput):
        ws.add_environment(pid, sid, "Bad Name", "http://127.0.0.1:9001")
    ws.add_environment(pid, sid, "staging", "http://127.0.0.1:9001")
    with pytest.raises(InvalidInput, match="重复"):
        ws.add_environment(pid, sid, "staging", "http://127.0.0.1:9002")


def test_default_environment_cannot_be_deleted(ws, site):
    pid, sid = site
    with pytest.raises(InvalidInput):
        ws.delete_environment(pid, sid, "default")


def test_run_selects_the_environment_and_rejects_unknown_ones(ws, site):
    from webprobe.schemas import TestSpec

    pid, sid = site
    ws.add_environment(pid, sid, "prod", "https://shop.example.com")
    suite = ws.create_suite(pid, sid, "c", "测试")
    proj = ws.suite_project(pid, sid, suite["id"])
    spec = TestSpec(id="CASE-1", title="t", requirements=[], steps=[],
                    assertions=[{"kind": "url_is", "target": "url", "source": "R-001",
                                 "expect": "/", "quote": "首页应可访问"}])
    spec.status = "approved"
    proj.save_spec(spec)

    with pytest.raises(NotFound, match="nope"):
        start_run(ws, JobManager(), pid, sid, suite["id"], environment="nope")
    # selecting a real environment is recorded on the suite
    start_run(ws, JobManager(), pid, sid, suite["id"], environment="prod")
    assert ws.get_suite(pid, sid, suite["id"])["environment"] == "prod"


def test_api_environment_flow(tmp_path):
    client = TestClient(create_app(tmp_path / "ws"))
    p = client.post("/api/projects", json={"name": "p"}).json()["id"]
    s = client.post(f"/api/projects/{p}/sites",
                    json={"name": "s", "base_url": "http://127.0.0.1:9000"}).json()["id"]
    base = f"/api/projects/{p}/sites/{s}"
    res = client.post(f"{base}/environments",
                      json={"name": "prod", "base_url": "https://shop.example.com",
                            "read_only": True})
    assert res.status_code == 201, res.text
    assert client.get(f"{base}/environments").json()[1]["read_only"] is True

    assert client.delete(f"{base}/environments/prod").status_code == 204
    assert client.delete(f"{base}/environments/default").status_code == 400
