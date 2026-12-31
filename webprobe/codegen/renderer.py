"""Deterministic code generation (design §5.2) — heuristic reasoner path.

The LLM path (codegen/agent.py) produces the same shape and passes the same
four guardrails; this renderer is what the system uses in zero-cost mode.
Tests are derived artifacts: `_generated.lock` pins the spec's semantic hash
and the AppModel hash, so upstream changes mark the file stale (§5.2).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..config import RoleTarget
from ..schemas import AppModel, SelectorCandidate, TestSpec


class CodegenError(ValueError):
    pass


def locator_expr(sel: SelectorCandidate, page_var: str = "page") -> str:
    if sel.strategy == "testid":
        return f'{page_var}.get_by_test_id("{_esc(sel.value)}")'
    if sel.strategy == "role_name":
        role, _, name = sel.value.partition("|")
        return f'{page_var}.get_by_role("{_esc(role)}", name="{_esc(name)}")'
    if sel.strategy == "label":
        return f'{page_var}.get_by_label("{_esc(sel.value)}")'
    if sel.strategy == "placeholder":
        return f'{page_var}.get_by_placeholder("{_esc(sel.value)}")'
    if sel.strategy == "text":
        return f'{page_var}.get_by_text("{_esc(sel.value)}", exact=True)'
    if sel.strategy == "css":
        return f'{page_var}.locator("{_esc(sel.value)}")'
    raise CodegenError(f"unknown selector strategy: {sel.strategy}")


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _snake(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()
    return slug or "case"


class TestRenderer:
    __test__ = False  # not a pytest test class

    def __init__(self, model: AppModel, base_url: str = ""):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.page_var = "page"

    # ---- resolution -------------------------------------------------------

    def _resolve(self, ref: str | None) -> str:
        if not ref:
            raise CodegenError("step/assertion 需要 element 引用")
        resolved = self.model.resolve(ref)
        if resolved is None:
            raise CodegenError(f"AppModel 中不存在元素引用 {ref} (element_ref 校验)")
        _node, element = resolved
        return locator_expr(element.best_selector(), self.page_var)

    def _url_expr(self, node_id: str | None) -> str:
        if not node_id:
            raise CodegenError("步骤需要 node 引用")
        node = self.model.node_by_id(node_id)
        if node is None:
            raise CodegenError(f"AppModel 中不存在节点 {node_id}")
        url = node.sample_url or node.url_template
        if self.base_url and url.startswith(self.base_url):
            # Emit BASE_URL-relative navigation so the same generated tests can
            # run against any configured environment without codegen.
            return f'BASE_URL + "{_esc(url[len(self.base_url):] or "/")}"'
        if url.startswith("http"):
            return f'"{_esc(url)}"'
        return f'BASE_URL + "{_esc(url)}"'

    # ---- rendering --------------------------------------------------------

    def render_steps(self, spec: TestSpec) -> list[str]:
        lines: list[str] = []
        for step in spec.steps:
            action, lowered = step.action, step.action.lower()
            nav = any(k in lowered for k in ("导航", "访问", "打开", "goto"))
            if nav and step.node:
                lines.append(f"    {self.page_var}.goto({self._url_expr(step.node)})")
                continue
            if step.element:
                if any(k in lowered for k in ("输入", "填写", "fill")):
                    loc = self._resolve(step.element)
                    lines.append(f'    {loc}.fill("{_esc(step.value or "")}")')
                    continue
                if any(k in lowered for k in ("点击", "提交", "应用", "click", "submit")):
                    lines.append(f"    {self._resolve(step.element)}.click()")
                    continue
                raise CodegenError(
                    f"无法渲染步骤: {action} (element={step.element})，"
                    "仅支持输入/填写/点击/提交/应用动作；拒绝静默改写为其他操作")
            raise CodegenError(
                f"无法渲染步骤: {action} (node={step.node}, element={step.element})，"
                "导航需含“导航/访问/打开”，交互需绑定元素")
        return lines
        for step in spec.steps:
            action, lowered = step.action, step.action.lower()
            if step.node and any(k in action for k in ("导航", "访问", "打开")) or "goto" in lowered:
                if step.node:
                    lines.append(f"    {self.page_var}.goto({self._url_expr(step.node)})")
                    continue
            if step.element and any(k in action for k in ("输入", "填写", "fill")):
                loc = self._resolve(step.element)
                lines.append(f'    {loc}.fill("{_esc(step.value or "")}")')
            elif step.element and any(k in action for k in ("点击", "提交", "应用", "click")):
                lines.append(f"    {self._resolve(step.element)}.click()")
            elif step.node:
                lines.append(f"    {self.page_var}.goto({self._url_expr(step.node)})")
            else:
                raise CodegenError(
                    f"无法渲染步骤: {action} (element={step.element}, node={step.node})"
                )
        return lines

    def render_assertions(self, spec: TestSpec) -> list[str]:
        lines: list[str] = []

        def emit(line: str, label: str) -> str:
            if len(line) + len(label) <= 99:
                return f"{line}{label}"
            return f"    {label.strip()}\n{line}"

        for a in spec.assertions:
            label = f"  # {a.source}"
            if a.kind == "llm_judged":
                raise CodegenError("llm_judged 断言需要 LLM 代码生成模式")
            if a.kind == "url_is":
                expect = _esc(a.expect or "")
                lines.append(emit(f'    expect({self.page_var}).to_have_url(re.compile(r"{expect}"))', label))
                continue
            loc = self._resolve(a.target)
            if a.kind == "visible_text":
                if a.expect is None and not a.is_frozen:
                    raise CodegenError(f"断言 {a.assertion_id} 期望值未填写(须经人工审核闸门)")
                lines.append(emit(f'    expect({loc}).to_have_text("{_esc(a.expect or "")}")', label))
            elif a.kind == "contains_text":
                lines.append(emit(f'    expect({loc}).to_contain_text("{_esc(a.expect or "")}")', label))
            elif a.kind == "not_match":
                lines.append(emit(f'    expect({loc}).not_to_contain_text("{_esc(a.expect_not or "")}")', label))
            elif a.kind == "element_visible":
                lines.append(emit(f"    expect({loc}).to_be_visible()", label))
            elif a.kind == "element_enabled":
                lines.append(emit(f"    expect({loc}).to_be_enabled()", label))
            elif a.kind == "count_gt":
                lines.append(emit(f"    expect({loc}).not_to_have_count(0)", label))
            else:
                raise CodegenError(f"未知断言类型: {a.kind}")
        return lines

    def render_test(self, spec: TestSpec) -> str:
        if spec.status not in ("approved", "active"):
            raise CodegenError(f"{spec.id} 未通过审核，不能生成代码 (状态 {spec.status})")
        if spec.unfilled_observed():
            raise CodegenError(f"{spec.id} 含未填写期望值的 observed 断言")

        role = next((pre.role for pre in spec.preconditions if pre.role), None)
        if role:
            # the role fixture IS the page: an authenticated context page.
            # Requesting pytest-playwright's bare `page` alongside would give
            # an anonymous page and every goto would bounce to /login.
            self.page_var = f"as_{role}"
            fixtures = [self.page_var, "invariants"]
        else:
            self.page_var = "page"
            fixtures = ["page", "invariants"]
        needs_re = any(a.kind == "url_is" for a in spec.assertions)

        body = self.render_steps(spec) + self.render_assertions(spec)
        body.append("    invariants.assert_clean()  # 不变量: console/5xx/unhandled rejection")

        markers = [
            f"@pytest.mark.{spec.priority.lower()}",
            f'@pytest.mark.spec("{spec.id}")',
        ]
        if spec.requirements:
            reqs = ", ".join(f'"{r}"' for r in spec.requirements)
            markers.append(f"@pytest.mark.requirements({reqs})")
        if spec.risk == "red":
            markers.append("@pytest.mark.destructive")

        imports = [
            "import os",
            "",
            "import pytest",
            "from playwright.sync_api import expect",
        ]
        if needs_re:
            imports.insert(1, "import re")

        return "\n".join([
            '"""Generated by WebProbe — do not edit by hand; re-run codegen instead.',
            "",
            f"Upstream: spec {spec.id} (semantic hash {spec.compute_semantic_hash()}).",
            '"""',
            "",
            *imports,
            "",
            'BASE_URL = os.environ.get("WEBPROBE_TARGET_BASE_URL", "http://127.0.0.1:8901")',
            "",
            "",
            *markers,
            f"def {_func_name(spec)}({', '.join(dict.fromkeys(fixtures))}):",
            f'    """{spec.title.replace(chr(34), chr(39))}"""',
            *body,
            "",
        ])


def _func_name(spec: TestSpec) -> str:
    return f"test_{_snake(spec.id)}_{_snake(spec.title)}"[:100]


_CONFTEST_HEADER = '''"""Generated by WebProbe — fixtures for the generated test suite.

Login state uses storageState (login once per session, §6.2): credentials are
injected at the tool layer from env vars and never appear in code, in specs,
or in any model context. The login reuses pytest-playwright's own `browser`
instance — a second sync_playwright() in-process would collide with it.
"""

import hashlib
import os
from pathlib import Path

import pytest

pytest_plugins = ["webprobe.execute.plugin"]

BASE_URL = os.environ.get("WEBPROBE_TARGET_BASE_URL", "http://127.0.0.1:8901")
AUTH_DIR = Path(__file__).parent / ".auth"
AUTH_KEY = hashlib.sha1(BASE_URL.encode()).hexdigest()[:8]


def _login(browser, username: str, password: str, path: str) -> str:
    if os.path.exists(path):
        return path
    context = browser.new_context()
    page = context.new_page()
    page.goto(BASE_URL + os.environ.get("WEBPROBE_LOGIN_PATH", "/login"))
    page.get_by_test_id("username").fill(username)
    page.get_by_test_id("password").fill(password)
    page.get_by_test_id("login-submit").click()
    page.wait_for_url("**/")
    context.storage_state(path=path)
    context.close()
    return path
'''


def render_conftest(roles: dict[str, RoleTarget] | None = None) -> str:
    """Generate conftest fixtures from the project's configured roles.

    Role names and password env var names must be identifier-safe; passwords
    themselves are never written to disk, only the env var name is referenced.
    """
    if roles is None:
        role_map = {
            "customer": RoleTarget("customer", "customer", "WEBPROBE_DEMO_CUSTOMER_PASSWORD", "/"),
            "admin": RoleTarget("admin", "admin", "WEBPROBE_DEMO_ADMIN_PASSWORD", "/"),
        }
        fallback_passwords = {"customer": "customer123", "admin": "admin123"}
    elif isinstance(roles, dict):
        role_map = {}
        for name, value in roles.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name):
                raise CodegenError(f"非法角色名: {name!r}")
            role_map[name] = value if isinstance(value, RoleTarget) else RoleTarget(role=name, **value)
        fallback_passwords = {}
    else:
        raise CodegenError("roles 必须是角色名到 RoleTarget 的映射")

    blocks = [_CONFTEST_HEADER]
    for name, rt in role_map.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", rt.password_env or ""):
            raise CodegenError(f"角色 {name} 的密码环境变量名无效: {rt.password_env!r}")
        default_pw = fallback_passwords.get(name, "")
        blocks.append(f'''

@pytest.fixture(scope="session")
def storage_state_{name}(browser):
    AUTH_DIR.mkdir(exist_ok=True)
    return _login(
        browser,
        os.environ.get("{name.upper()}_USERNAME", {rt.username!r}),
        os.environ.get("{rt.password_env}", {default_pw!r}),
        str(AUTH_DIR / f"{name}.{{AUTH_KEY}}.json"),
    )


@pytest.fixture
def as_{name}(browser, storage_state_{name}):
    context = browser.new_context(storage_state=storage_state_{name})
    yield context.new_page()
    context.close()
''')
    return "".join(blocks)


# ---- generated.lock (§5.2) ----------------------------------------------


def _model_version(model: AppModel) -> str:
    from ..schemas import model_hash

    return model_hash(model)


def write_lock(tests_dir: Path, spec: TestSpec, model: AppModel, rel_path: str) -> None:
    lock_path = tests_dir / "_generated.lock"
    lock = json.loads(lock_path.read_text()) if lock_path.exists() else {}
    lock[rel_path] = {
        "spec_id": spec.id,
        "spec_version": spec.compute_semantic_hash(),
        "model_version": _model_version(model),
    }
    lock_path.write_text(json.dumps(lock, indent=2, ensure_ascii=False))


def is_stale(tests_dir: Path, spec: TestSpec, model: AppModel, rel_path: str) -> bool:
    lock_path = tests_dir / "_generated.lock"
    if not lock_path.exists():
        return True
    lock = json.loads(lock_path.read_text())
    entry = lock.get(rel_path)
    if entry is None:
        return True
    return (entry.get("spec_version") != spec.compute_semantic_hash()
            or entry.get("model_version") != _model_version(model))
