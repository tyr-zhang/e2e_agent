"""Workspace hierarchy: project → site → suite, validation, and the id guard."""

from __future__ import annotations

import pytest
import yaml

from webprobe.workspace import InvalidInput, NotFound, Workspace


@pytest.fixture
def ws(tmp_path) -> Workspace:
    return Workspace(tmp_path / "ws")


@pytest.fixture
def site(ws):
    p = ws.create_project("电商")
    s = ws.create_site(p["id"], "商城", "https://shop.example.com/",
                       roles=[{"name": "admin", "username": "a@x.test",
                               "password_env": "SHOP_ADMIN_PASSWORD", "landing": "/admin"}])
    return p["id"], s["id"]


def test_project_site_suite_hierarchy(ws, site):
    pid, sid = site
    assert [p["name"] for p in ws.list_projects()] == ["电商"]
    assert ws.list_sites(pid)[0]["suites"] == 0
    suite = ws.create_suite(pid, sid, "下单流程", "用户可以下单\n购物车数量不能为负")
    assert suite["status"] == "idle"
    assert ws.list_sites(pid)[0]["suites"] == 1
    assert ws.get_suite(pid, sid, suite["id"])["name"] == "下单流程"


def test_site_url_is_normalised_and_validated(ws):
    pid = ws.create_project("p")["id"]
    s = ws.create_site(pid, "s", " https://a.example.com/ ")
    assert s["base_url"] == "https://a.example.com"
    with pytest.raises(InvalidInput):
        ws.create_site(pid, "s", "example.com")


def test_role_stores_env_name_never_password(ws):
    pid = ws.create_project("p")["id"]
    s = ws.create_site(pid, "s", "https://a.example.com",
                       roles=[{"name": "admin", "password_env": "A_PASSWORD"}])
    assert s["roles"][0]["password_env"] == "A_PASSWORD"
    assert "password:" not in yaml.safe_dump(s)
    with pytest.raises(InvalidInput):  # a literal password is not an env var name
        ws.create_site(pid, "s", "https://a.example.com",
                       roles=[{"name": "admin", "password_env": "hunter2"}])
    with pytest.raises(InvalidInput):
        ws.create_site(pid, "s", "https://a.example.com",
                       roles=[{"name": "Bad Name", "password_env": "X_PASS"}])


def test_instructions_required_and_become_requirements(ws, site):
    pid, sid = site
    with pytest.raises(InvalidInput):
        ws.create_suite(pid, sid, "x", "   ")
    suite = ws.create_suite(pid, sid, "x", "用户可以登录\n\n搜索结果不能为空")
    req = (ws.suite_dir(pid, sid, suite["id"]) / "requirements" / "instructions.md").read_text()
    assert "R-001: 用户可以登录" in req
    assert "R-002: 搜索结果不能为空" in req
    project = ws.suite_project(pid, sid, suite["id"])
    assert [r["id"] for r in project.requirements()] == ["R-001", "R-002"]


def test_suite_config_synced_from_site(ws, site):
    pid, sid = site
    suite = ws.create_suite(pid, sid, "x", "测试")
    ws.update_site(pid, sid, base_url="https://new.example.com")
    project = ws.suite_project(pid, sid, suite["id"])
    targets = yaml.safe_load((project.root / "config" / "targets.yaml").read_text())
    assert targets["base_url"] == "https://new.example.com"
    assert targets["default_role"] == "admin"
    assert targets["roles"]["admin"]["password_env"] == "SHOP_ADMIN_PASSWORD"


def test_update_instructions_rewrites_requirements(ws, site):
    pid, sid = site
    suite = ws.create_suite(pid, sid, "x", "旧说明")
    ws.update_suite(pid, sid, suite["id"], instructions="新说明一\n新说明二")
    req = (ws.suite_dir(pid, sid, suite["id"]) / "requirements" / "instructions.md").read_text()
    assert "R-001: 新说明一" in req and "旧说明" not in req


def test_ids_are_guarded_against_traversal(ws, site):
    pid, sid = site
    for bad in ("../etc", "a/b", "..", "", "UPPER"):
        with pytest.raises(NotFound):
            ws.project_dir(bad)
    with pytest.raises(NotFound):
        ws.get_site(pid, "../" + sid)
    with pytest.raises(NotFound):
        ws.get_suite(pid, sid, "c-missing")


def test_delete_cascades(ws, site):
    pid, sid = site
    suite = ws.create_suite(pid, sid, "x", "测试")
    ws.delete_site(pid, sid)
    with pytest.raises(NotFound):
        ws.get_suite(pid, sid, suite["id"])
    ws.delete_project(pid)
    assert ws.list_projects() == []
