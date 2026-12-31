"""PilotModel — a deterministic `agents.Model` implementation (heuristic mode).

The whole agent machinery (Runner loop, tool calls, structured outputs,
guardrails, max_turns) is the real Agents SDK; only the "reasoning" behind
each turn is a deterministic pilot function. This is what makes the system
hermetic and zero-cost to verify. Switching config to reasoner=llm swaps in
a real model with zero changes to tools, guardrails, or orchestration.

Pilot contract:
    pilot(input_items, output_schema_name, tool_names) -> PilotResult
        ("tools", [(tool_name, args_dict), ...])   — emit tool calls
        ("final", dict | pydantic model | str)     — emit final output
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from agents import Model, ModelResponse, Usage
from agents.models.interface import ModelTracing
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

PilotResult = tuple[Literal["tools", "final"], Any]
Pilot = Callable[[list[Any], str | None, list[str]], PilotResult]


def parse_conversation(input_items: list[Any]) -> dict[str, Any]:
    """Extract task text, tool calls and (name-paired) tool outputs from the
    OpenAI Responses-format input list."""
    task = ""
    calls: list[tuple[str, str, dict]] = []  # (call_id, name, args)
    outputs: list[tuple[str, str]] = []  # (call_id, output text)

    def text_of(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict):
                    parts.append(str(part.get("text") or ""))
                else:
                    parts.append(str(getattr(part, "text", "") or ""))
            return "\n".join(p for p in parts if p)
        return str(content or "")

    for item in input_items:
        if isinstance(item, dict):
            if item.get("type") == "function_call":
                try:
                    args = json.loads(item.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                calls.append((item.get("call_id") or "", item.get("name") or "", args))
            elif item.get("type") == "function_call_output":
                outputs.append((item.get("call_id") or "", str(item.get("output") or "")))
            elif item.get("role") in ("user", "developer", "system"):
                task = task or text_of(item.get("content"))
        else:  # pydantic item objects
            kind = getattr(item, "type", None)
            if kind == "function_call":
                try:
                    args = json.loads(getattr(item, "arguments", None) or "{}")
                except json.JSONDecodeError:
                    args = {}
                calls.append((getattr(item, "call_id", "") or "",
                              getattr(item, "name", "") or "", args))
            elif kind == "function_call_output":
                outputs.append((getattr(item, "call_id", "") or "",
                                str(getattr(item, "output", "") or "")))
            elif getattr(item, "role", None) in ("user", "developer", "system"):
                task = task or text_of(getattr(item, "content", None))

    call_names = {call_id: (name, args) for call_id, name, args in calls}
    paired: list[tuple[str, dict]] = []
    import ast

    for call_id, output_text in outputs:
        name, _args = call_names.get(call_id, ("", {}))
        parsed: Any = output_text
        for attempt in (json.loads, ast.literal_eval):
            try:
                parsed = attempt(output_text)
                break
            except (json.JSONDecodeError, ValueError, SyntaxError, TypeError):
                continue
        # the SDK may also wrap non-string returns as {"result": "<repr>"}
        if isinstance(parsed, dict) and set(parsed) == {"result"} \
                and isinstance(parsed["result"], str):
            try:
                parsed = ast.literal_eval(parsed["result"])
            except (ValueError, SyntaxError):
                parsed = parsed["result"]
        paired.append((name, parsed if isinstance(parsed, dict) else {"result": parsed}))
    return {"task": task, "calls": calls, "tool_outputs": paired,
            "call_names": call_names}


@dataclass
class PilotModel(Model):
    pilot: Pilot
    model_name: str = "webprobe-heuristic"

    async def get_response(
        self, system_instructions, input, model_settings, tools, output_schema,
        handoffs, tracing: ModelTracing, *, previous_response_id, conversation_id, prompt,
    ) -> ModelResponse:
        del system_instructions, model_settings, handoffs, previous_response_id, \
            conversation_id, prompt, tracing
        tool_names = [t.name for t in tools] if tools else []
        schema_name = output_schema.name() if output_schema is not None else None
        mode, payload = self.pilot(list(input) if isinstance(input, list) else [input],
                                   schema_name, tool_names)
        import os as _os

        if _os.environ.get("WEBPROBE_DEBUG"):
            conv = parse_conversation(list(input) if isinstance(input, list) else [input])
            print(f"[pilot] mode={mode} schema={schema_name} tools={tool_names}")
            print(f"[pilot] task={conv['task'][:200]!r}")
            for name, out in conv["tool_outputs"][-3:]:
                print(f"[pilot]   tool_out {name}: {str(out)[:300]!r}")
            print(f"[pilot]   -> {str(payload)[:300]!r}")
        usage = Usage(requests=1, input_tokens=0, output_tokens=0)
        if mode == "tools":
            items = []
            for name, args in payload:
                call_id = f"call_{uuid.uuid4().hex[:12]}"
                items.append(ResponseFunctionToolCall(
                    id=f"fc_{uuid.uuid4().hex[:12]}", call_id=call_id, name=name,
                    arguments=json.dumps(args, ensure_ascii=False), type="function_call",
                ))
            return ModelResponse(output=items, usage=usage, response_id=None)
        # final
        if isinstance(payload, str):
            text = payload
        elif hasattr(payload, "model_dump_json"):
            text = payload.model_dump_json()
        else:
            text = json.dumps(payload, ensure_ascii=False)
        message = ResponseOutputMessage(
            id=f"msg_{uuid.uuid4().hex[:12]}", role="assistant",
            content=[ResponseOutputText(text=text, annotations=[], type="output_text")],
            type="message", status="completed",
        )
        return ModelResponse(output=[message], usage=usage, response_id=None)

    async def stream_response(self, *args, **kwargs):
        raise NotImplementedError("heuristic mode does not stream")

    @property
    def model(self) -> str:  # used by get_default_model_settings
        return self.model_name
