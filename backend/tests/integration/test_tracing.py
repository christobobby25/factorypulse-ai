"""M4 exit criterion: one OpenTelemetry trace spans reading → execution.

Telemetry → anomaly → incident → agent task → agent run (model and tool calls) → approval request → (a person
approves over HTTP) → execution. The run and the approval wait in database rows between processes; both carry the
traceparent, so the whole chain is one connected trace. The approver's HTTP request is its own trace, attached to
the execution dispatch as a span link.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from factorypulse.core import telemetry
from factorypulse.core.config import Settings
from tests.agent_support import clean, decide, line_fleet, make_incident, owner_exec, run_agents, run_executor

pytestmark = pytest.mark.db
API = "/api/v1"


@pytest.fixture(scope="module")
def exporter() -> Iterator[InMemorySpanExporter]:
    telemetry.configure_telemetry("factorypulse-test")  # no-op if the app already configured the provider
    provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider)
    exp = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exp))
    yield exp
    exp.clear()


@pytest.fixture(scope="module")
def traced(
    exporter: InMemorySpanExporter,
    database: dict[str, str],
    settings: Settings,
    client: Any,
    auth: Callable[..., dict[str, str]],
) -> dict[str, Any]:
    clean(database)
    exporter.clear()
    line = next(r["scope_id"] for r in client.get(f"{API}/me", headers=auth("maintenance_technician")).json()["roles"])
    fleet = line_fleet(database, line)
    incident_id = make_incident(database, fleet, fleet[0])
    assert run_agents(settings) >= 1
    h = auth("maintenance_manager")
    approval = client.get(f"{API}/approvals", headers=h, params={"incident_id": str(incident_id)}).json()["items"][0]
    r = decide(client, h, approval["id"], comment="Approved: trace test")
    assert r.status_code == 200, r.text
    assert run_executor(settings) == 1
    spans = list(exporter.get_finished_spans())
    execute = next(s for s in spans if s.name == "action.execute MAINTENANCE_WORK_ORDER")
    trace_id = execute.context.trace_id
    return {
        "spans": spans,
        "trace": [s for s in spans if s.context.trace_id == trace_id],
        "trace_id": trace_id,
        "incident_id": incident_id,
        "approval_id": approval["id"],
    }


def _names(spans: list[ReadableSpan]) -> list[str]:
    return [s.name for s in spans]


def test_one_trace_runs_from_reading_to_execution(traced: dict[str, Any]) -> None:
    names = _names(traced["trace"])
    for expected in (
        "simulator.tick",  # the reading (the Event Hubs send span on the live path)
        "anomaly.detect",
        "publish anomalies",
        "process correlator",
        "publish agent-tasks",
        "process agent-tasks",
        "agent.run maintenance",
        "execute_tool get_incident",
        "execute_tool create_maintenance_request",
        "publish approval-events",
        "approval.dispatch",
        "publish action-execution",
        "process action-execution",
        "action.execute MAINTENANCE_WORK_ORDER",
    ):
        assert expected in names, f"{expected!r} missing from the trace: {sorted(set(names))}"
    assert any(n.startswith("chat ") for n in names), "model calls are spans in the run"


def test_the_trace_is_one_connected_tree(traced: dict[str, Any]) -> None:
    spans = traced["trace"]
    ids = {s.context.span_id for s in spans}
    roots = [s for s in spans if s.parent is None]
    assert [r.name for r in roots] == ["simulator.tick"]
    orphans = [s.name for s in spans if s.parent is not None and s.parent.span_id not in ids]
    assert orphans == [], "every span's parent is in the same trace"


def test_execution_follows_the_proposal_and_links_the_human_decision(traced: dict[str, Any]) -> None:
    by_id = {s.context.span_id: s for s in traced["trace"]}

    def ancestors(span: ReadableSpan) -> list[str]:
        out = []
        while span.parent is not None and span.parent.span_id in by_id:
            span = by_id[span.parent.span_id]
            out.append(span.name)
        return out

    execute = next(s for s in traced["trace"] if s.name == "action.execute MAINTENANCE_WORK_ORDER")
    chain = ancestors(execute)
    # execution → dispatch → the agent's proposal tool call → the agent run → … → the reading
    assert chain.index("approval.dispatch") < chain.index("execute_tool create_maintenance_request")
    assert chain.index("execute_tool create_maintenance_request") < chain.index("agent.run maintenance")
    assert chain[-1] == "simulator.tick"

    dispatch = next(s for s in traced["trace"] if s.name == "approval.dispatch")
    assert len(dispatch.links) == 1
    link = dispatch.links[0].context
    assert link.trace_id != traced["trace_id"], "the approver's request is its own trace"
    decision_spans = [s for s in traced["spans"] if s.context.trace_id == link.trace_id]
    assert any(s.kind == trace.SpanKind.SERVER and "decision" in s.name for s in decision_spans), _names(decision_spans)


def test_trace_ids_are_recorded_on_the_run_and_the_audit_trail(
    traced: dict[str, Any], database: dict[str, str]
) -> None:
    hex_id = format(traced["trace_id"], "032x")
    run_trace, run_parent = owner_exec(
        database, "SELECT trace_id, traceparent FROM agent_runs WHERE incident_id = %s", (traced["incident_id"],)
    )[0]
    assert run_trace == hex_id and run_parent.split("-")[1] == hex_id
    approval_parent = owner_exec(
        database, "SELECT traceparent FROM approval_requests WHERE id = %s", (traced["approval_id"],)
    )[0][0]
    assert approval_parent.split("-")[1] == hex_id
    # Audit events written by the agent carry the investigation's trace; the decision carries its request's trace.
    agent_audit = owner_exec(
        database,
        "SELECT DISTINCT trace_id FROM audit_events WHERE actor_type = 'AGENT' AND action = 'approval.request' "
        "AND resource_id = %s",
        (traced["approval_id"],),
    )
    assert agent_audit == [(hex_id,)]
    decision_trace = owner_exec(
        database,
        "SELECT trace_id FROM audit_events WHERE action = 'approval.decide' AND resource_id = %s",
        (traced["approval_id"],),
    )[0][0]
    assert decision_trace and decision_trace != hex_id
