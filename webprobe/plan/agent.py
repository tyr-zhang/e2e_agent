"""The planner agent (design §4.2) — turns AppModel + requirements into
intent-level TestSpecs. No browser tools: it only reads the model, so
planning can be re-run freely without re-exploring (§2.2 payoff).

Deterministic post-processing (§4.2) strips suspicious assertions into the
defect queue before anything reaches the review gate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from agents import (
    Agent,
    GuardrailFunctionOutput,
    RunConfig,
    RunContextWrapper,
    function_tool,
    output_guardrail,
)
from agents.run_config import ToolExecutionConfig

from ..config import ModelConfig
from ..patterns.engine import post_process
from ..reason.pilots import planner_pilot
from ..reason.scripted import PilotModel
from ..schemas import AppModel, DefectCandidate, SpecPlan, TestSpec


@dataclass
class PlanContext:
    model: AppModel
    requirements: list[dict[str, str]] = field(default_factory=list)
    flows: list[dict[str, Any]] = field(default_factory=list)
    existing_spec_ids: list[str] = field(default_factory=list)


# ---- tools (LLM mode uses these; the heuristic pilot works from the task) --

@function_tool
def read_app_model(ctx: RunContextWrapper[PlanContext]) -> dict:
    """读取完整站点模型 (AppModel)."""
    return {"nodes": [
        {"node_id": n.node_id, "url_template": n.url_template,
         "title": n.title, "purpose": n.purpose,
         "elements": [{"element_id": e.element_id, "kind": e.kind,
                       "name": e.name, "danger": e.danger}
                      for e in n.elements],
         "forms": [{"form_id": f.form_id, "fields": [
             {"field_id": fl.field_id, "required": fl.required} for fl in f.fields]}
             for f in n.forms],
         "observed_texts": [{"element_id": o.element_id, "text": o.text}
                            for o in n.observed_texts],
         "invariant_findings": [f"{f.type}: {f.detail}"
                                for f in n.invariant_findings],
         "requires_role": n.requires_role}
        for n in ctx.context.model.nodes]}


@function_tool
def read_requirements(ctx: RunContextWrapper[PlanContext], query: str) -> dict:
    """按关键词搜索需求条目,返回需求 ID 与原文."""
    hits = [r for r in ctx.context.requirements if query in r.get("text", "")]
    return {"matches": hits}


@function_tool
def list_existing_specs(ctx: RunContextWrapper[PlanContext]) -> dict:
    """列出现有用例 ID,避免重复生成."""
    return {"existing": ctx.context.existing_spec_ids}


@output_guardrail
def element_ref_guard(ctx: RunContextWrapper[PlanContext], agent: Agent,
                      output: SpecPlan) -> GuardrailFunctionOutput:
    """机械校验:TestSpec 引用的每个 node.element 必须在 AppModel 中真实存在."""
    model = ctx.context.model
    problems: list[str] = []
    seen_ids: set[str] = set()
    for spec in output.specs:
        if spec.id in seen_ids:
            problems.append(f"{spec.id}: 本批用例 ID 重复")
        seen_ids.add(spec.id)
        for step in spec.steps:
            if step.node and model.node_by_id(step.node) is None:
                problems.append(f"{spec.id}: 步骤引用不存在的节点 {step.node}")
            if step.element and model.resolve(step.element) is None:
                problems.append(f"{spec.id}: 步骤引用不存在的元素 {step.element}")
        for assertion in spec.assertions:
            if assertion.target and "." in (assertion.target or "") \
                    and assertion.target != "url" and model.resolve(assertion.target) is None:
                problems.append(f"{spec.id}: 断言引用不存在的元素 {assertion.target}")
    if problems:
        return GuardrailFunctionOutput(
            output_info={"problems": problems}, tripwire_triggered=True)
    return GuardrailFunctionOutput(output_info={}, tripwire_triggered=False)


def _quiet_tracing(model_cfg):
    """Heuristic mode has no API key — keep the SDK's tracing client quiet."""
    from agents import set_tracing_disabled

    if model_cfg.reasoner == "heuristic":
        set_tracing_disabled(True)


def make_planner(model_cfg: ModelConfig) -> Agent[PlanContext]:
    _quiet_tracing(model_cfg)
    if model_cfg.reasoner == "heuristic":
        model = PilotModel(pilot=planner_pilot)
    else:
        model = model_cfg.model_name
    return Agent(
        name="planner",
        instructions=_INSTRUCTIONS,
        model=model,
        tools=[read_app_model, read_requirements, list_existing_specs],
        output_type=SpecPlan,
        output_guardrails=[element_ref_guard],
    )


def serialize_task(ctx: PlanContext) -> str:
    """Compact task payload: everything the planner needs in one message."""
    return json.dumps({
        "nodes": [
            {"node_id": n.node_id, "url_template": n.url_template,
             "sample_url": n.sample_url, "title": n.title,
             "elements": [{"element_id": e.element_id, "kind": e.kind,
                           "name": e.name, "danger": e.danger, "count": e.count}
                          for e in n.elements],
             "forms": [{"form_id": f.form_id,
                        "fields": [{"field_id": fl.field_id, "required": fl.required}
                                   for fl in f.fields],
                        "submit_element": f.submit_element}
                       for f in n.forms],
             "observed_texts": [{"element_id": o.element_id, "text": o.text}
                                for o in n.observed_texts],
             "invariant_findings": [f"{f.type}: {f.detail}"
                                    for f in n.invariant_findings],
             "requires_role": n.requires_role}
            for n in ctx.model.nodes
        ],
        "requirements": ctx.requirements,
        "flows": ctx.flows,
        "existing_specs": ctx.existing_spec_ids,
    }, ensure_ascii=False)


async def run_planner(model_cfg: ModelConfig, context: PlanContext) -> tuple[list[TestSpec], list[DefectCandidate], list[str]]:
    """Plan → guardrail → deterministic post-process (strip suspicious into
    the defect queue). Returns (specs, defect_candidates, notes)."""
    from agents import Runner

    planner = make_planner(model_cfg)
    result = await Runner.run(planner, serialize_task(context), context=context,
                              run_config=RunConfig(tool_execution=ToolExecutionConfig(
                                  max_function_tool_concurrency=1)))
    plan: SpecPlan = result.final_output
    specs, defects = post_process(plan.specs, _pattern_config(), defect_seq_start=1)
    notes = list(plan.notes)
    return specs, defects, notes


def _pattern_config():
    from ..config import PatternConfig

    return PatternConfig.load(None)


_INSTRUCTIONS = """\
你是 WebProbe 的用例规划智能体 (planner)。你依据站点模型 (AppModel) 与需求文档,
生成**意图级**测试用例 (TestSpec)。你没有浏览器 — 你只读模型。

生成策略 (按优先级):
1. 关键流程正向用例 — flows 中的每条主流程至少一个 happy path
2. 需求覆盖补齐 — 给没有用例的需求条目生成
3. 表单校验用例 — 必填/边界/空提交
4. 权限矩阵 — 多角色 × 关键页面,检查越权
5. 不变量驱动 — 基于探索发现的问题反向生成健康用例

铁律:
- 每条断言必须带 source: invariant:* / R-xxx(附需求原文 quote) / observed(附实际值与问题)
- observed 断言**禁止**预填 expect — 期望值必须留给人工填写
- 引用的 node/element 必须来自 AppModel(会被机械校验)
- 金额相关断言优先绑定"不得为负"类不变量
- risk: 会写数据的用例标 yellow,不可逆动作标 red(red 用例只断言入口存在,不执行)
"""
