"""Workspace: 项目 → 站点 → 案例集, persisted as plain files.

    <workspace>/
      projects/<pid>/
        project.yaml                 name, created_at
        sites/<sid>/
          site.yaml                  name, base_url, roles (env var *names* only)
          suites/<suid>/             a webprobe Project directory (one 案例集)
            suite.yaml               name, instructions, status, message
            config/  requirements/  app_model/  specs/  tests/  runs/

A 案例集 is a complete webprobe Project, so explore → plan → codegen → run
reuses the existing pipeline unchanged. The 测试说明 become requirement lines
(R-001, R-002, …), which is how the planner and explorer already consume intent.
Passwords are never stored: a role only names the environment variable holding it.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .project import Project

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
ROLE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
BUSY = frozenset({"exploring", "running"})


class NotFound(LookupError):
    pass


class InvalidInput(ValueError):
    pass


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def new_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


def default_reasoner() -> str:
    explicit = os.environ.get("WEBPROBE_REASONER")
    if explicit:
        return explicit
    return "llm" if os.environ.get("OPENAI_API_KEY") else "heuristic"


def _clean_name(name: str, label: str = "名称") -> str:
    name = (name or "").strip()
    if not name:
        raise InvalidInput(f"{label}不能为空")
    if len(name) > 80:
        raise InvalidInput(f"{label}不能超过 80 个字符")
    return name


def _clean_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not re.match(r"^https?://[^\s/]+", url):
        raise InvalidInput("URL 必须以 http:// 或 https:// 开头")
    return url


def _clean_roles(roles: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    out, seen = [], set()
    for role in roles or []:
        name = str(role.get("name", "")).strip()
        if not ROLE_RE.match(name):
            raise InvalidInput(f"角色名 {name!r} 只能用小写字母、数字、下划线，且以字母开头")
        if name in seen:
            raise InvalidInput(f"角色名重复: {name}")
        seen.add(name)
        env = str(role.get("password_env", "")).strip()
        if not ENV_RE.match(env):
            raise InvalidInput(f"角色 {name} 的密码环境变量名无效（如 SHOP_ADMIN_PASSWORD）")
        out.append({
            "name": name,
            "username": str(role.get("username", "")).strip(),
            "password_env": env,
            "landing": str(role.get("landing", "/") or "/").strip() or "/",
        })
    return out


DEFAULT_ENV = "default"
ENV_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def _all_environments(site: dict[str, Any]) -> list[dict[str, Any]]:
    """The site's own address is the `default` environment; `environments` adds
    more (staging, prod, …)."""
    primary = {"name": DEFAULT_ENV, "base_url": site["base_url"], "read_only": False}
    return [primary, *site.get("environments", [])]


def _instructions_to_requirements(instructions: str) -> str:
    lines = [ln.strip() for ln in instructions.splitlines() if ln.strip()]
    body = [f"R-{i:03d}: {ln}" for i, ln in enumerate(lines, start=1)]
    return "# 测试说明\n\n" + "\n".join(body) + "\n"


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        (self.root / "projects").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ paths

    def _id(self, value: str, label: str) -> str:
        if not isinstance(value, str) or not ID_RE.match(value):
            raise NotFound(f"无效的{label} ID: {value}")
        return value

    def project_dir(self, pid: str) -> Path:
        d = self.root / "projects" / self._id(pid, "项目")
        if not (d / "project.yaml").exists():
            raise NotFound(f"项目不存在: {pid}")
        return d

    def site_dir(self, pid: str, sid: str) -> Path:
        d = self.project_dir(pid) / "sites" / self._id(sid, "站点")
        if not (d / "site.yaml").exists():
            raise NotFound(f"站点不存在: {sid}")
        return d

    def suite_dir(self, pid: str, sid: str, suid: str) -> Path:
        d = self.site_dir(pid, sid) / "suites" / self._id(suid, "案例集")
        if not (d / "suite.yaml").exists():
            raise NotFound(f"案例集不存在: {suid}")
        return d

    # ---------------------------------------------------------- projects

    def list_projects(self) -> list[dict[str, Any]]:
        out = []
        for d in sorted((self.root / "projects").iterdir()):
            if (d / "project.yaml").exists():
                meta = _read(d / "project.yaml")
                meta["sites"] = len(list((d / "sites").glob("*/site.yaml")))
                out.append(meta)
        return sorted(out, key=lambda m: m.get("created_at", ""), reverse=True)

    def create_project(self, name: str) -> dict[str, Any]:
        meta = {"id": new_id("p"), "name": _clean_name(name, "项目名"), "created_at": _now()}
        d = self.root / "projects" / meta["id"]
        _write(d / "project.yaml", meta)
        (d / "sites").mkdir()
        return meta

    def get_project(self, pid: str) -> dict[str, Any]:
        return _read(self.project_dir(pid) / "project.yaml")

    def delete_project(self, pid: str) -> None:
        shutil.rmtree(self.project_dir(pid))

    # ------------------------------------------------------------- sites

    def list_sites(self, pid: str) -> list[dict[str, Any]]:
        self.get_project(pid)
        out = []
        for path in sorted((self.project_dir(pid) / "sites").glob("*/site.yaml")):
            meta = _read(path)
            meta["suites"] = len(list((path.parent / "suites").glob("*/suite.yaml")))
            out.append(meta)
        return sorted(out, key=lambda m: m.get("created_at", ""), reverse=True)

    def create_site(self, pid: str, name: str, base_url: str,
                    roles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        self.get_project(pid)
        url = _clean_url(base_url)
        meta = {"id": new_id("s"), "name": _clean_name(name, "站点名"),
                "base_url": url, "roles": _clean_roles(roles),
                "created_at": _now()}
        _write(self.project_dir(pid) / "sites" / meta["id"] / "site.yaml", meta)
        return meta

    def get_site(self, pid: str, sid: str) -> dict[str, Any]:
        return _read(self.site_dir(pid, sid) / "site.yaml")

    def update_site(self, pid: str, sid: str, *, name: str | None = None,
                    base_url: str | None = None,
                    roles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        path = self.site_dir(pid, sid) / "site.yaml"
        meta = _read(path)
        if name is not None:
            meta["name"] = _clean_name(name, "站点名")
        if base_url is not None:
            meta["base_url"] = _clean_url(base_url)
        if roles is not None:
            meta["roles"] = _clean_roles(roles)
        _write(path, meta)
        return meta

    def delete_site(self, pid: str, sid: str) -> None:
        shutil.rmtree(self.site_dir(pid, sid))

    # ------------------------------------------------------ environments

    def environments(self, pid: str, sid: str) -> list[dict[str, Any]]:
        site = self.get_site(pid, sid)
        return _all_environments(site)

    def resolve_environment(self, pid: str, sid: str, name: str) -> dict[str, Any]:
        for env in self.environments(pid, sid):
            if env["name"] == name:
                return env
        raise NotFound(f"环境不存在: {name}")

    def add_environment(self, pid: str, sid: str, name: str, base_url: str,
                        read_only: bool = False) -> dict[str, Any]:
        path = self.site_dir(pid, sid) / "site.yaml"
        meta = _read(path)
        name = (name or "").strip()
        if not ENV_NAME_RE.match(name) or name == DEFAULT_ENV:
            raise InvalidInput("环境名只能用小写字母、数字、连字符，且不能是 default")
        if any(e["name"] == name for e in meta.get("environments", [])):
            raise InvalidInput(f"环境名重复: {name}")
        url = _clean_url(base_url)
        entry = {"name": name, "base_url": url, "read_only": bool(read_only)}
        meta.setdefault("environments", []).append(entry)
        _write(path, meta)
        return entry

    def delete_environment(self, pid: str, sid: str, name: str) -> None:
        if name == DEFAULT_ENV:
            raise InvalidInput("默认环境不能删除，只能通过编辑站点修改地址")
        path = self.site_dir(pid, sid) / "site.yaml"
        meta = _read(path)
        before = len(meta.get("environments", []))
        meta["environments"] = [e for e in meta.get("environments", []) if e["name"] != name]
        if len(meta["environments"]) == before:
            raise NotFound(f"环境不存在: {name}")
        _write(path, meta)

    # ------------------------------------------------------------ suites

    def list_suites(self, pid: str, sid: str) -> list[dict[str, Any]]:
        out = []
        for path in sorted((self.site_dir(pid, sid) / "suites").glob("*/suite.yaml")):
            out.append(_read(path))
        return sorted(out, key=lambda m: m.get("created_at", ""), reverse=True)

    def create_suite(self, pid: str, sid: str, name: str, instructions: str) -> dict[str, Any]:
        instructions = _clean_instructions(instructions)
        meta = {
            "id": new_id("c"), "name": _clean_name(name, "案例集名"),
            "instructions": instructions, "status": "idle", "message": "",
            "environment": DEFAULT_ENV,
            "reasoner": default_reasoner(), "created_at": _now(), "updated_at": _now(),
        }
        d = self.site_dir(pid, sid) / "suites" / meta["id"]
        Project.init(d)
        _write(d / "suite.yaml", meta)
        self._sync(d, self.get_site(pid, sid), meta)
        return meta

    def set_suite_environment(self, pid: str, sid: str, suid: str, name: str) -> dict[str, Any]:
        self.resolve_environment(pid, sid, name)  # 404 if unknown
        d = self.suite_dir(pid, sid, suid)
        meta = _read(d / "suite.yaml")
        meta["environment"] = name
        _write(d / "suite.yaml", meta)
        return meta

    def get_suite(self, pid: str, sid: str, suid: str) -> dict[str, Any]:
        return _read(self.suite_dir(pid, sid, suid) / "suite.yaml")

    def update_suite(self, pid: str, sid: str, suid: str, *, name: str | None = None,
                     instructions: str | None = None) -> dict[str, Any]:
        d = self.suite_dir(pid, sid, suid)
        meta = _read(d / "suite.yaml")
        if name is not None:
            meta["name"] = _clean_name(name, "案例集名")
        if instructions is not None:
            meta["instructions"] = _clean_instructions(instructions)
        meta["updated_at"] = _now()
        _write(d / "suite.yaml", meta)
        if instructions is not None:
            (d / "requirements" / "instructions.md").write_text(
                _instructions_to_requirements(meta["instructions"]), encoding="utf-8")
        return meta

    def set_suite_state(self, pid: str, sid: str, suid: str, *, status: str,
                        message: str = "", current_run: str | None = None) -> dict[str, Any]:
        d = self.suite_dir(pid, sid, suid)
        meta = _read(d / "suite.yaml")
        meta.update(status=status, message=message, updated_at=_now())
        if current_run is not None:
            meta["current_run"] = current_run
        elif status not in ("running",):
            meta.pop("current_run", None)
        _write(d / "suite.yaml", meta)
        return meta

    def append_event(self, pid: str, sid: str, suid: str, kind: str, message: str) -> None:
        path = self.suite_dir(pid, sid, suid) / "events.jsonl"
        record = {"at": _now(), "kind": kind, "message": message}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def read_events(self, pid: str, sid: str, suid: str, limit: int = 200) -> list[dict[str, Any]]:
        path = self.suite_dir(pid, sid, suid) / "events.jsonl"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
        return [json.loads(line) for line in lines if line.strip()]

    def delete_suite(self, pid: str, sid: str, suid: str) -> None:
        shutil.rmtree(self.suite_dir(pid, sid, suid))

    def suite_project(self, pid: str, sid: str, suid: str) -> Project:
        """The suite as a webprobe Project, with targets.yaml synced from the site
        and the suite's environment (so edits take effect on the next run)."""
        d = self.suite_dir(pid, sid, suid)
        suite = _read(d / "suite.yaml")
        env = self.resolve_environment(pid, sid, suite.get("environment", DEFAULT_ENV))
        self._sync(d, self.get_site(pid, sid), suite, env)
        return Project(d)

    @staticmethod
    def _sync(d: Path, site: dict[str, Any], suite: dict[str, Any],
              env: dict[str, Any] | None = None) -> None:
        env = env or _all_environments(site)[0]
        roles = {r["name"]: {"username": r["username"], "password_env": r["password_env"],
                             "landing": r["landing"]} for r in site.get("roles", [])}
        default_role = next(iter(roles), "anonymous")
        _write(d / "config" / "targets.yaml", {
            "name": f"{site['name']} · {env['name']}", "base_url": env["base_url"],
            "read_only": env["read_only"],
            "roles": roles, "default_role": default_role,
        })
        _write(d / "config" / "model.yaml", {
            "reasoner": suite.get("reasoner", default_reasoner()),
            "model_name": os.environ.get("WEBPROBE_MODEL", "gpt-5.5"),
            "reasoning_effort": "high",
        })
        (d / "requirements" / "instructions.md").write_text(
            _instructions_to_requirements(suite["instructions"]), encoding="utf-8")


def _clean_instructions(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise InvalidInput("测试说明不能为空：描述你希望测试哪些功能、流程或规则")
    if len(text) > 20000:
        raise InvalidInput("测试说明过长（上限 20000 字符）")
    return text
