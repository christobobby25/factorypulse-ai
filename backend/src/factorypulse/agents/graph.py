"""The tool-using agent loop as a LangGraph state graph (ADR-0001)::

    START → model ─┬─(tool calls)→ tools → model …
                   ├─(answer)────→ finalize ─┬─(valid)→ END
                   │                         └─(invalid, once)→ model (forced final answer)
                   └─(cancelled / budget / model error)→ END

Limits are enforced in the nodes: ``max_steps`` model calls (the last one is forced to answer without tools),
a per-org token budget checked *before* every model call, and cancellation checked between steps. The run's
wall-clock limit is applied around the whole graph by the runner.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ValidationError

from factorypulse.agents.findings import check_evidence
from factorypulse.agents.gateway import UUID_RE, ToolGateway
from factorypulse.agents.llm import ChatModel, ChatResponse, Message, ModelError, ToolCall, Usage, assistant_message
from factorypulse.agents.recorder import StepRecorder
from factorypulse.core import telemetry


class AgentState(TypedDict, total=False):
    messages: list[Message]
    model_calls: int
    repairs: int
    force_final: bool
    pending_tools: bool
    findings: dict[str, Any] | None
    outcome: str | None  # terminal status when the graph stops early
    error: str | None


def build_graph(
    *,
    model: ChatModel,
    gateway: ToolGateway,
    recorder: StepRecorder,
    output_model: type[BaseModel],
    max_steps: int,
    max_output_tokens: int,
    budget_exceeded: Callable[[], Awaitable[bool]],
    pricing: Callable[[str, Usage], float],
) -> Any:
    schema = output_model.model_json_schema()
    tools = [t.schema() for t in gateway.available()]

    async def model_node(state: AgentState) -> AgentState:
        if recorder.cancel_requested:
            return {"outcome": "CANCELLED", "error": "cancelled by request"}
        if await budget_exceeded():
            await recorder.guardrail_step(summary={"check": "token_budget"}, error="daily token budget exceeded")
            return {"outcome": "BUDGET_EXCEEDED", "error": "The organization's daily token budget is exhausted"}
        calls = state.get("model_calls", 0)
        force = state.get("force_final", False) or calls >= max_steps - 1
        messages = list(state["messages"])
        if force and not state.get("force_final"):
            messages.append(
                {"role": "user", "content": "Step limit reached. Give your final findings now as JSON; no more tools."}
            )
        started = time.monotonic()
        model_name = getattr(model, "name", "?")
        try:
            with telemetry.span(
                f"chat {model_name}",
                attributes={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": model_name,
                    "gen_ai.request.max_tokens": max_output_tokens,
                },
            ) as span:
                response: ChatResponse = await model.complete(
                    messages,
                    [] if force else tools,
                    response_schema=schema if force else None,
                    max_tokens=max_output_tokens,
                )
                cost = pricing(response.model, response.usage)
                span.set_attribute("gen_ai.response.model", response.model or model_name)
                span.set_attribute("gen_ai.usage.input_tokens", response.usage.prompt_tokens)
                span.set_attribute("gen_ai.usage.output_tokens", response.usage.completion_tokens)
                span.set_attribute("factorypulse.cost_usd", cost)
            labels = {"gen_ai.request.model": response.model or model_name}
            telemetry.agent_tokens.add(response.usage.prompt_tokens, {**labels, "gen_ai.token.type": "input"})
            telemetry.agent_tokens.add(response.usage.completion_tokens, {**labels, "gen_ai.token.type": "output"})
            telemetry.agent_cost_usd.add(cost, labels)
        except ModelError as exc:
            await recorder.model_step(
                model=getattr(model, "name", "?"),
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                latency_ms=int((time.monotonic() - started) * 1000),
                summary={"forced_final": force},
                error=str(exc)[:500],
            )
            return {"outcome": "FAILED", "error": f"model call failed: {exc}"}
        await recorder.model_step(
            model=response.model or getattr(model, "name", "?"),
            prompt_tokens=response.usage.prompt_tokens,
            completion_tokens=response.usage.completion_tokens,
            cost_usd=cost,
            latency_ms=int((time.monotonic() - started) * 1000),
            summary={
                "tool_calls": [c.name for c in response.tool_calls],
                "answered": response.content is not None and not response.tool_calls,
                "forced_final": force,
            },
        )
        messages.append(assistant_message(response))
        return {
            "messages": messages,
            "model_calls": calls + 1,
            "pending_tools": bool(response.tool_calls) and not force,
        }

    async def tools_node(state: AgentState) -> AgentState:
        messages = list(state["messages"])
        last = messages[-1]
        for raw in last.get("tool_calls") or []:
            if recorder.cancel_requested:
                break
            call = ToolCall(
                id=raw["id"], name=raw["function"]["name"], arguments=json.loads(raw["function"]["arguments"])
            )
            payload = await gateway.call(call)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(payload, default=str)})
        return {"messages": messages, "pending_tools": False}

    async def finalize_node(state: AgentState) -> AgentState:
        content = state["messages"][-1].get("content") or ""
        problem: str
        try:
            findings = output_model.model_validate_json(_strip_fences(content))
        except ValidationError as exc:
            problem = f"Output does not match the schema: {exc.errors()[:5]}"
        else:
            unknown = check_evidence(findings, set(gateway.run.evidence))
            dumped = findings.model_dump(mode="json")
            foreign = sorted({m.lower() for m in UUID_RE.findall(json.dumps(dumped))} - gateway.run.seen_ids)
            if not unknown and not foreign:
                return {"findings": dumped}
            problem = (
                f"evidence_refs not produced by this run: {unknown[:10]}"
                if unknown
                else f"ids that appear in no tool result of this run: {foreign[:5]}"
            )
        await recorder.guardrail_step(
            summary={"check": "output_validation", "problem": problem[:500]}, error=problem[:500]
        )
        if state.get("repairs", 0) >= 1:
            return {"outcome": "FAILED", "error": f"invalid final output: {problem[:300]}"}
        messages = list(state["messages"])
        messages.append(
            {
                "role": "user",
                "content": f"Your final answer was rejected: {problem[:800]}. Reply with corrected JSON only, "
                f"citing only refs that appear in tool results.",
            }
        )
        return {"messages": messages, "repairs": state.get("repairs", 0) + 1, "force_final": True}

    def after_model(state: AgentState) -> str:
        if state.get("outcome"):
            return END
        return "tools" if state.get("pending_tools") else "finalize"

    def after_tools(state: AgentState) -> str:
        return END if recorder.cancel_requested else "model"

    def after_finalize(state: AgentState) -> str:
        return END if state.get("findings") is not None or state.get("outcome") else "model"

    graph = StateGraph(AgentState)
    graph.add_node("model", model_node)
    graph.add_node("tools", tools_node)
    graph.add_node("finalize", finalize_node)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", after_model, ["tools", "finalize", END])
    graph.add_conditional_edges("tools", after_tools, ["model", END])
    graph.add_conditional_edges("finalize", after_finalize, ["model", END])
    return graph.compile()


def _strip_fences(text: str) -> str:
    """Accept answers wrapped in a Markdown code fence, which some models add despite instructions."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.split("\n", 1)[1] if "\n" in stripped else ""
        stripped = stripped.rsplit("```", 1)[0]
    return stripped.strip()
