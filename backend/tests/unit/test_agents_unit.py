"""Agent building blocks without a database: model adapter, effective permissions, evidence checks, versioning."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from factorypulse.agents import llm
from factorypulse.agents.definitions import AGENTS, MAINTENANCE, DefinitionDriftError, _plan, resolve
from factorypulse.agents.findings import MaintenanceFindings, check_evidence
from factorypulse.agents.llm import ModelError, OpenAICompatibleChatModel, ToolSchema
from factorypulse.agents.pricing import cost_usd
from factorypulse.agents.runner import effective_grants
from factorypulse.authz.engine import Assignment, Principal

ORG = uuid.uuid4()
FACTORY = "o_1.f_2"
LINE = "o_1.f_2.d_3.l_4"


def _model(handler: Any, **kw: Any) -> OpenAICompatibleChatModel:
    return OpenAICompatibleChatModel(
        base_url="https://models.example/inference",
        model="gpt-4.1-mini",
        api_key="k",
        transport=httpx.MockTransport(handler),
        **kw,
    )


def test_openai_adapter_parses_tool_calls_and_usage() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {"url": str(request.url), "auth": request.headers["authorization"], "body": json.loads(request.content)}
        )
        return httpx.Response(
            200,
            json={
                "model": "gpt-4.1-mini-2025",
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {"id": "c1", "function": {"name": "get_incident", "arguments": '{"incident_id": "x"}'}}
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 7},
            },
        )

    tools = [ToolSchema("get_incident", "d", {"type": "object"})]
    resp = asyncio.run(_model(handler).complete([{"role": "user", "content": "hi"}], tools))
    assert resp.tool_calls[0].name == "get_incident" and resp.tool_calls[0].arguments == {"incident_id": "x"}
    assert resp.usage.prompt_tokens == 120 and resp.model == "gpt-4.1-mini-2025"
    assert seen[0]["url"] == "https://models.example/inference/chat/completions"
    assert seen[0]["auth"] == "Bearer k"
    assert seen[0]["body"]["tools"][0]["function"]["name"] == "get_incident"


def test_openai_adapter_retries_429_honouring_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    monkeypatch.setattr(llm.asyncio, "sleep", fake_sleep)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(429, headers={"retry-after": "2"}, text="slow down")
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    resp = asyncio.run(_model(handler).complete([], []))
    assert resp.content == "{}" and calls["n"] == 3 and sleeps == [2.0, 2.0]


def test_openai_adapter_does_not_retry_client_errors() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, text="bad request")

    with pytest.raises(ModelError, match="400"):
        asyncio.run(_model(handler).complete([], []))
    assert calls["n"] == 1


def test_azure_adapter_uses_deployment_url_and_api_key_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    asyncio.run(_model(handler, azure_api_version="2024-10-21").complete([], []))
    assert seen[0].url.path == "/inference/openai/deployments/gpt-4.1-mini/chat/completions"
    assert seen[0].url.params["api-version"] == "2024-10-21"
    assert seen[0].headers["api-key"] == "k" and "authorization" not in seen[0].headers


def test_agent_ceiling_never_includes_forbidden_permissions() -> None:
    for spec in AGENTS.values():
        for perm in spec.allowed_permissions:
            assert not perm.endswith((":approve", ":delete")), perm
            assert not perm.startswith(("user:", "role_assignment:", "audit_event:")), perm


def test_incident_runs_are_limited_to_the_incident_factory() -> None:
    grants = effective_grants(
        ["telemetry:read", "approval_request:create"], trigger="INCIDENT", run_scope=LINE, user=None
    )
    assert grants == (("telemetry:read", FACTORY, None), ("approval_request:create", FACTORY, None))


def test_user_runs_intersect_with_the_initiator() -> None:
    allowed = list(MAINTENANCE.allowed_permissions)
    manager = Principal(uuid.uuid4(), ORG, assignments=(Assignment("maintenance_manager", FACTORY),))
    grants = effective_grants(allowed, trigger="USER", run_scope=LINE, user=manager)
    perms = {g[0] for g in grants}
    assert "approval_request:create" in perms and "telemetry:read" in perms
    assert all(g[1] == FACTORY for g in grants)
    assert not any(p.endswith(":approve") for p in perms)  # the manager's own approve right never transfers
    for role, scope in (("data_analyst", "o_1"), ("maintenance_technician", LINE), ("executive", "o_1")):
        user = Principal(uuid.uuid4(), ORG, assignments=(Assignment(role, scope),))
        perms = {g[0] for g in effective_grants(allowed, trigger="USER", run_scope=LINE, user=user)}
        assert "approval_request:create" not in perms, role
        assert all(p.endswith(":read") for p in perms), role
    # a user with no access contributes nothing
    assert effective_grants(allowed, trigger="USER", run_scope=LINE, user=Principal(uuid.uuid4(), ORG)) == ()


def test_executive_field_restriction_carries_into_agent_runs() -> None:
    exec_user = Principal(uuid.uuid4(), ORG, assignments=(Assignment("executive", "o_1"),))
    grants = effective_grants(list(MAINTENANCE.allowed_permissions), trigger="USER", run_scope=LINE, user=exec_user)
    agent = Principal(uuid.uuid4(), ORG, direct_grants=grants)
    assert agent.field_restriction("telemetry:read", LINE) == frozenset({"aggregated"})


def test_evidence_check_rejects_unknown_refs() -> None:
    findings = MaintenanceFindings.model_validate(
        {
            "summary": "s",
            "condition_assessment": "c",
            "failure_mode_hypotheses": [{"text": "t", "confidence": 0.5, "evidence_refs": ["T2", "T9"]}],
            "recommendations": [{"text": "r", "priority": "P2", "evidence_refs": ["T3"]}],
        }
    )
    assert check_evidence(findings, {"T2", "T3"}) == ["T9"]
    assert check_evidence(findings, {"T2", "T3", "T9"}) == []


def test_definitions_are_versioned_and_drift_is_refused() -> None:
    assert resolve("orchestrator").agent_key == "orchestrator"
    with pytest.raises(KeyError):
        resolve("finance")
    assert MAINTENANCE.definition_id == uuid.uuid5(uuid.NAMESPACE_URL, "factorypulse:agent:maintenance:1.1.0")
    assert len(MAINTENANCE.prompt_sha256) == 64
    same = SimpleNamespace(prompt_sha256=MAINTENANCE.prompt_sha256, tool_keys=list(MAINTENANCE.tool_keys))
    assert _plan(None, MAINTENANCE) is True
    assert _plan(same, MAINTENANCE) is False
    with pytest.raises(DefinitionDriftError):
        _plan(SimpleNamespace(prompt_sha256="0" * 64, tool_keys=same.tool_keys), MAINTENANCE)


def test_free_providers_cost_nothing() -> None:
    usage = llm.Usage(10_000, 1_000)
    assert cost_usd("openai/gpt-4.1-mini", usage, "github") == 0.0
    assert cost_usd("playbook-1", usage, "playbook") == 0.0
    assert cost_usd("gpt-4.1-mini", usage, "azure_openai") == pytest.approx(0.0056)


def test_every_agent_can_use_every_tool_it_declares() -> None:
    """A tool whose permissions are outside the agent's ceiling would never be offered: a silent misconfiguration."""
    from factorypulse.agents.definitions import AGENTS
    from factorypulse.agents.runner import toolset

    assert set(AGENTS) == {"orchestrator", "maintenance", "production", "quality", "supply_chain"}
    for spec in AGENTS.values():
        tools = toolset(spec)
        assert [t.key for t in tools] == list(spec.tool_keys)
        for tool in tools:
            assert set(tool.permissions) <= set(spec.allowed_permissions), (spec.agent_key, tool.key)
        assert spec.prompt.strip(), spec.agent_key
        # Only the orchestrator delegates, and it never proposes actions itself.
        delegates = any(t.key.startswith("handoff_to_") for t in tools)
        assert delegates == (spec.agent_key == "orchestrator")
        if delegates:
            assert not any(t.side_effect for t in tools)
