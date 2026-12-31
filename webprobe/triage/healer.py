"""Selector self-healing (design §7.3) — heals selectors, never assertions.

Hard boundary, enforced mechanically: the healer's only write capability is
replacing one exact locator-call expression with another. The match is
receiver-agnostic (`page.` / `as_customer.` / any variable) but restricted to
locator-producing calls — string literals inside expect(...to_have_text) are
structurally unreachable.

    selector_drift (high confidence)
      → healer 从新 AppModel 找语义对应元素
      → 产出最小 diff(只改选择器行)
      → 重跑该用例 → 通过则提交待审补丁；仍失败升级为 real_bug 候选
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from ..schemas import HealPatch, ModelDiff, SelectorChange


class HealError(ValueError):
    pass


_CALL_PATTERNS = {
    "testid": lambda v: rf'([A-Za-z_]\w*)\.get_by_test_id\("{re.escape(v)}"\)',
    "label": lambda v: rf'([A-Za-z_]\w*)\.get_by_label\("{re.escape(v)}"\)',
    "placeholder": lambda v: rf'([A-Za-z_]\w*)\.get_by_placeholder\("{re.escape(v)}"\)',
    "text": lambda v: rf'([A-Za-z_]\w*)\.get_by_text\("{re.escape(v)}"(?:,\s*exact=True)?\)',
    "css": lambda v: rf'([A-Za-z_]\w*)\.locator\("{re.escape(v)}"\)',
}


def _pattern_for(locator_spec: str) -> re.Pattern:
    strategy, _, value = locator_spec.partition(":")
    strategy, value = strategy.strip(), value.strip()
    if strategy == "role_name":
        role, _, name = value.partition("|")
        return re.compile(
            rf'([A-Za-z_]\w*)\.get_by_role\("{re.escape(role)}",\s*name="{re.escape(name)}"\)'
        )
    builder = _CALL_PATTERNS.get(strategy)
    if builder is None:
        raise HealError(f"未知选择器策略: {strategy}")
    return re.compile(builder(value))


def _new_call(locator_spec: str, receiver: str) -> str:
    strategy, _, value = locator_spec.partition(":")
    strategy, value = strategy.strip(), value.strip()
    v = value.replace('"', '\\"')
    if strategy == "role_name":
        role, _, name = value.partition("|")
        return f'{receiver}.get_by_role("{role}", name="{name}")'
    if strategy == "testid":
        return f'{receiver}.get_by_test_id("{v}")'
    if strategy == "label":
        return f'{receiver}.get_by_label("{v}")'
    if strategy == "placeholder":
        return f'{receiver}.get_by_placeholder("{v}")'
    if strategy == "text":
        return f'{receiver}.get_by_text("{v}", exact=True)'
    if strategy == "css":
        return f'{receiver}.locator("{v}")'
    raise HealError(f"未知选择器策略: {strategy}")


class Healer:
    def propose(self, test_file: Path, change: SelectorChange, spec_id: str) -> HealPatch:
        if change.old_best == change.new_best:
            raise HealError("新旧选择器相同，无需自愈")
        source = test_file.read_text(encoding="utf-8")
        if not _pattern_for(change.old_best).search(source):
            raise HealError(
                f"无法自愈: 测试文件中未找到选择器表达式 {change.old_best!r} "
                f"(healer 只能替换定位器表达式，绝不触碰断言)"
            )
        return HealPatch(
            spec_id=spec_id,
            test_file=str(test_file),
            element_ref=f"{change.node_id}.{change.element_id}",
            old_locator=change.old_best,
            new_locator=change.new_best,
        )

    def apply(self, patch: HealPatch, test_file: Path | None = None) -> HealPatch:
        path = Path(patch.test_file if test_file is None else test_file)
        source = path.read_text(encoding="utf-8")
        pattern = _pattern_for(patch.old_locator)
        match = pattern.search(source)
        if match is None:
            raise HealError(f"补丁目标不存在: {patch.old_locator!r}")
        receiver = match.group(1)
        patched = source[:match.start()] + _new_call(patch.new_locator, receiver) + source[match.end():]
        # mechanical safety net: only ever a locator expression changed
        ast.parse(patched)
        path.write_text(patched, encoding="utf-8")
        patch.applied = True
        return patch

    def find_change_for(self, diff: ModelDiff, element_ref: str) -> SelectorChange | None:
        node_id, _, element_id = element_ref.partition(".")
        for change in diff.selector_changes:
            if change.node_id == node_id and change.element_id == element_id:
                return change
        return None
