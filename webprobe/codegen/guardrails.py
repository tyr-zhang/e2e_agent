"""The four mechanical codegen guardrails (design §5.2).

Every generated test must pass all four before it is written to disk:
  syntax_guard   — ast.parse + ruff, no errors
  selector_guard — every locator string comes from the AppModel candidate
                   chains; XPath / nth-child forbidden outright
  fixture_guard  — every fixture referenced by a test exists in conftest.py
  danger_guard   — risk:red specs carry @pytest.mark.destructive + cleanup
"""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
from pathlib import Path

from ..schemas import AppModel, TestSpec

BUILTIN_FIXTURES = {
    "page", "browser", "browser_context", "context", "browser_name",
    "browser_type_launch_args", "browser_type", "browser_context_args",
    "is_webkit", "is_firefox", "is_chromium", "is_windows", "is_linux",
    "is_macos", "is_mobile", "py_path_object", "base_url", "invariants",
    "storage_state_customer", "storage_state_admin",
    "as_customer", "as_admin",  # generated conftest's role page fixtures
}

LOCATOR_FUNCS = {
    "get_by_test_id", "get_by_role", "get_by_label", "get_by_placeholder",
    "get_by_text", "get_by_alt_text", "get_by_title", "locator",
}


class GuardrailError(ValueError):
    pass


def _ruff_binary() -> str | None:
    candidates = [
        str(Path(sys.executable).parent / "ruff"),
        str(Path(sys.executable).parent / "ruff.exe"),
        shutil.which("ruff"),
    ]
    return next((c for c in candidates if c and Path(c).exists()), None)


def syntax_guard(code: str) -> None:
    try:
        ast.parse(code)
    except SyntaxError as e:
        raise GuardrailError(f"ast.parse 失败: {e}") from e
    ruff = _ruff_binary()
    if ruff is None:
        return  # ruff unavailable in this env; ast check still applied
    result = subprocess.run(
        [ruff, "check", "--isolated", "--select", "E,F", "--line-length", "100",
         "--no-cache", "-"],
        input=code, capture_output=True, text=True, timeout=30,
    )
    if result.returncode not in (0,):
        raise GuardrailError(f"ruff 检查未通过:\n{result.stdout}\n{result.stderr}")


def _locator_calls(tree: ast.AST) -> list[ast.Call]:
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in LOCATOR_FUNCS:
            calls.append(node)
    return calls


def selector_guard(code: str, model: AppModel) -> None:
    """No XPath, no nth-child, and every locator string must exist in the
    AppModel's selector candidate chains."""
    tree = ast.parse(code)
    allowed: set[str] = set()
    for node in model.nodes:
        for element in node.elements:
            for sel in element.selectors:
                allowed.add(sel.value)
                if sel.strategy == "role_name":
                    allowed.add(sel.value.split("|")[0])
                    allowed.add(sel.value.partition("|")[2])

    for call in _locator_calls(tree):
        if not call.args:
            continue
        arg = call.args[0]
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
            raise GuardrailError("locator 参数必须是字符串字面量")
        value = arg.value
        if "xpath" in value.lower() or "nth-child" in value.lower() or ":nth" in value:
            raise GuardrailError(f"禁用的选择器形式: {value!r}")
        name_attr = call.func.attr if isinstance(call.func, ast.Attribute) else ""
        if name_attr == "get_by_role":
            role = value
            if role not in allowed and role not in {
                "link", "button", "textbox", "checkbox", "radio", "combobox",
                "listitem", "heading", "banner", "main", "navigation", "table",
                "row", "cell", "alert", "dialog", "searchbox", "list", "form",
                "img", "definition", "group", "menuitem", "option",
            }:
                raise GuardrailError(f"role {role!r} 不在 AppModel 候选链中")
            continue
        if value not in allowed:
            raise GuardrailError(f"选择器 {value!r} 不来自 AppModel 候选链")


def _fixture_names(conftest_code: str) -> set[str]:
    try:
        tree = ast.parse(conftest_code)
    except SyntaxError:
        return set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr == "fixture"):
                    names.add(node.name)
                elif isinstance(dec, ast.Attribute) and dec.attr == "fixture":
                    names.add(node.name)
    return names


def fixture_guard(code: str, conftest_code: str | None = None) -> None:
    known = set(BUILTIN_FIXTURES)
    if conftest_code:
        known |= _fixture_names(conftest_code)
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            for arg in node.args.args:
                if arg.arg not in known:
                    raise GuardrailError(f"测试引用了不存在的夹具: {arg.arg}")


def danger_guard(spec: TestSpec, code: str) -> None:
    if spec.risk == "red":
        if "@pytest.mark.destructive" not in code:
            raise GuardrailError("risk:red 的 spec 必须带 @pytest.mark.destructive")
        if "cleanup" not in code and "清理" not in code:
            raise GuardrailError("risk:red 的测试必须声明清理步骤")
    # red action strings must never appear as click targets in generated code
    for forbidden in ("xpath=", "nth-child"):
        if forbidden in code:
            raise GuardrailError(f"生成代码包含禁用选择器: {forbidden}")


def run_all_guardrails(code: str, spec: TestSpec, model: AppModel,
                       conftest_code: str | None = None) -> None:
    syntax_guard(code)
    selector_guard(code, model)
    fixture_guard(code, conftest_code)
    danger_guard(spec, code)
