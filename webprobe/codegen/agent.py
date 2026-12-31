"""Codegen agent (design §5.2) — LLM mode wrapper; heuristic mode renders
deterministically. Both paths funnel through the same four guardrails and
write the same artifact shape (test file + _generated.lock entry)."""

from __future__ import annotations

from agents import Agent, RunConfig, Runner
from agents.run_config import ToolExecutionConfig
from pydantic import BaseModel

from ..codegen.guardrails import run_all_guardrails
from ..codegen.renderer import TestRenderer
from ..config import ModelConfig
from ..reason.pilots import codegen_pilot
from ..reason.scripted import PilotModel
from ..schemas import AppModel, TestSpec


class GeneratedTest(BaseModel):
    code: str
    spec_id: str


def make_codegen(model_cfg: ModelConfig) -> Agent:
    if model_cfg.reasoner == "heuristic":
        model = PilotModel(pilot=codegen_pilot)
    else:
        model = model_cfg.model_name
    return Agent(
        name="codegen",
        instructions=_INSTRUCTIONS,
        model=model,
        tools=[],
        output_type=GeneratedTest,
    )


async def generate_test(model_cfg: ModelConfig, spec: TestSpec,
                        model: AppModel, conftest_code: str,
                        base_url: str = "") -> str:
    """One spec → one guarded test file. The renderer is the heuristic path;
    the agent path produces the same shape. Guardrails reject anything that
    references selectors outside the AppModel candidate chains."""
    import json

    if model_cfg.reasoner == "heuristic":
        renderer = TestRenderer(model, base_url=base_url)
        code = renderer.render_test(spec)
    else:
        agent = make_codegen(model_cfg)
        task = json.dumps({
            "spec": spec.model_dump(),
            "model": model.model_dump(),
            "base_url": base_url,
        }, ensure_ascii=False)
        result = await Runner.run(agent, task,
                                  run_config=RunConfig(tool_execution=ToolExecutionConfig(
                                      max_function_tool_concurrency=1)))
        code = result.final_output.code
    run_all_guardrails(code, spec, model, conftest_code)
    return code


def feature_dir(spec_id: str) -> str:
    return spec_id.rsplit("-", 1)[0] if "-" in spec_id else "general"


_INSTRUCTIONS = """\
你是 WebProbe 的代码生成智能体 (codegen)。输入是一个已通过人工审核的 TestSpec 与
站点模型 (AppModel)。产出 pytest-playwright 测试代码。

铁律:
- 选择器只能来自 AppModel 的候选链,优先级: testid > role_name > label >
  placeholder > text > css;禁止 XPath 与 nth-child
- 每个测试带 @pytest.mark.spec("<id>") 与优先级 marker
- risk: red 的 spec 必须带 @pytest.mark.destructive
- 断言使用 playwright expect() 机械判定;末尾调用 invariants.assert_clean()
- 不发明夹具:只用 conftest 中存在的 (as_<role>, page, invariants)
"""
