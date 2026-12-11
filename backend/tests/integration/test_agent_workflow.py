"""M3 vertical slice, end to end against the real database and workers:

overheating telemetry → anomaly → incident → agent task → orchestrator run → handoff to the maintenance specialist
(child run; playbook model, tool gateway)
→ PENDING approval request → maintenance manager approves (If-Match + Idempotency-Key) → executor → work order
→ technician completes it; audit trail complete and hash chain intact.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest

from factorypulse.core.config import Settings
from tests.agent_support import (
    clean,
    decide,
    line_fleet,
    make_incident,
    owner_exec,
    run_agents,
    run_executor,
)

pytestmark = pytest.mark.db
API = "/api/v1"


@pytest.fixture(scope="module")
def flow(
    database: dict[str, str], settings: Settings, client: Any, auth: Callable[..., dict[str, str]]
) -> dict[str, Any]:
    clean(database)
    line = next(r["scope_id"] for r in client.get(f"{API}/me", headers=auth("maintenance_technician")).json()["roles"])
    fleet = line_fleet(database, line)
    target = fleet[0]
    incident_id = make_incident(database, fleet, target)
    runs = run_agents(settings)
    return {"incident_id": incident_id, "machine_id": target.info.machine_id, "runs": runs, "line": line}


def test_incident_triggers_a_successful_maintenance_run(
    flow: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    assert flow["runs"] >= 1
    h = auth("maintenance_manager")
    runs = client.get(f"{API}/agent-runs", headers=h, params={"incident_id": str(flow["incident_id"])}).json()["items"]
    assert len(runs) == 1
    run = client.get(f"{API}/agent-runs/{runs[0]['id']}", headers=h).json()
    assert run["status"] == "SUCCEEDED", run["error"]
    assert run["trigger"] == "INCIDENT" and run["agent_key"] == "orchestrator" and run["parent_run_id"] is None
    assert run["definition_version"] == "1.0.0"
    plan = run["output"]["findings"]
    assert plan["specialists_consulted"] == ["maintenance"]
    assert [a["action_type"] for a in plan["actions"]] == ["MAINTENANCE_WORK_ORDER"]
    assert plan["actions"][0]["proposed_by"] == "maintenance"
    assert "overheating" in plan["summary"].lower()
    refs = set(run["output"]["evidence"])
    for h_ in plan["root_cause_hypotheses"]:
        assert set(h_["evidence_refs"]) <= refs
    assert len(run["output"]["approval_request_ids"]) == 1
    steps = client.get(f"{API}/agent-runs/{run['id']}/steps", headers=h).json()
    tools = [s["tool_key"] for s in steps if s["kind"] == "TOOL_CALL"]
    assert tools == ["get_incident", "get_factory_metrics", "handoff_to_maintenance"]

    # The specialist ran as a child run: its own definition, trace and findings.
    assert [c["agent_key"] for c in run["children"]] == ["maintenance"]
    child = client.get(f"{API}/agent-runs/{run['children'][0]['id']}", headers=h).json()
    assert child["parent_run_id"] == run["id"] and child["trigger"] == "INCIDENT"
    assert child["status"] == "SUCCEEDED" and child["definition_version"] == "1.1.0"
    assert child["output"]["approval_request_ids"] == run["output"]["approval_request_ids"]
    findings = child["output"]["findings"]
    assert "overheating" in findings["summary"].lower()
    child_refs = set(child["output"]["evidence"])
    for h_ in findings["failure_mode_hypotheses"]:
        assert set(h_["evidence_refs"]) <= child_refs
    steps = client.get(f"{API}/agent-runs/{child['id']}/steps", headers=h).json()
    tools = [s["tool_key"] for s in steps if s["kind"] == "TOOL_CALL"]
    assert tools[0] == "get_incident"
    assert {
        "get_machine_status",
        "get_machine_anomalies",
        "get_machine_history",
        "get_maintenance_history",
        "search_knowledge",
    } <= set(tools)
    assert tools[-1] == "create_maintenance_request"
    assert all(s["authz_decision"] == "ALLOW" for s in steps if s["kind"] == "TOOL_CALL")
    assert any(s["kind"] == "MODEL_CALL" for s in steps)

    incident = client.get(f"{API}/incidents/{flow['incident_id']}", headers=h).json()
    assert incident["status"] == "INVESTIGATING"


def test_proposal_is_pending_with_evidence(
    flow: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    h = auth("maintenance_manager")
    items = client.get(f"{API}/approvals", headers=h, params={"incident_id": str(flow["incident_id"])}).json()["items"]
    assert len(items) == 1
    a = client.get(f"{API}/approvals/{items[0]['id']}", headers=h).json()
    assert a["status"] == "PENDING"
    assert a["action_type"] == "MAINTENANCE_WORK_ORDER"
    assert a["payload"]["machine_id"] == str(flow["machine_id"])
    assert a["requested_by_user_id"] is None and a["proposed_by_agent_run_id"]
    assert a["evidence"] and all("step_id" in e for e in a["evidence"])
    assert a["can_decide"] is True
    assert a["agent_run"]["status"] == "SUCCEEDED"
    mine = client.get(f"{API}/approvals", headers=h, params={"mine": "pending_my_decision"}).json()["items"]
    assert a["id"] in {m["id"] for m in mine}


def test_approval_executes_once_and_creates_the_work_order(
    flow: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]], settings: Settings, database: dict[str, str]
) -> None:
    h = auth("maintenance_manager")
    approval = client.get(f"{API}/approvals", headers=h, params={"incident_id": str(flow["incident_id"])}).json()[
        "items"
    ][0]
    etag = client.get(f"{API}/approvals/{approval['id']}", headers=h).headers["ETag"]
    key = str(uuid.uuid4())
    body = {"decision": "APPROVE", "comment": "Agreed: inspect the cooling circuit this shift."}
    hdrs = {**h, "If-Match": etag, "Idempotency-Key": key}
    r = client.post(f"{API}/approvals/{approval['id']}/decision", headers=hdrs, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED"
    # replay: same key + body → same response, no second decision
    again = client.post(f"{API}/approvals/{approval['id']}/decision", headers=hdrs, json=body)
    assert again.status_code == 200 and again.headers.get("Idempotent-Replayed") == "true"
    assert again.json() == r.json()
    # same key, different body → client error
    other = client.post(f"{API}/approvals/{approval['id']}/decision", headers=hdrs, json={**body, "decision": "REJECT"})
    assert other.status_code == 422

    assert run_executor(settings) == 1
    # a duplicate delivery of the same execute message is a no-op
    owner_exec(
        database,
        "INSERT INTO bus_messages (id, queue, message_key, type, organization_id, envelope) "
        "SELECT gen_random_uuid(), queue, message_key, type, organization_id, envelope FROM bus_messages "
        "WHERE queue = 'action-execution' LIMIT 1",
    )
    assert run_executor(settings) == 1

    detail = client.get(f"{API}/approvals/{approval['id']}", headers=h).json()
    assert detail["status"] == "EXECUTED"
    assert detail["work_order_id"]
    wos = client.get(f"{API}/work-orders", headers=h, params={"incident_id": str(flow["incident_id"])}).json()["items"]
    assert len(wos) == 1
    wo = wos[0]
    assert wo["id"] == detail["work_order_id"]
    assert wo["status"] == "APPROVED" and wo["wo_number"].startswith("WO-")
    assert wo["approval_request_id"] == approval["id"]
    incident = client.get(f"{API}/incidents/{flow['incident_id']}", headers=h).json()
    assert incident["status"] == "MITIGATING"


def test_work_order_lifecycle_and_technician_rules(
    flow: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    mgr, tech = auth("maintenance_manager"), auth("maintenance_technician")
    wo = client.get(f"{API}/work-orders", headers=mgr, params={"incident_id": str(flow["incident_id"])}).json()[
        "items"
    ][0]
    url = f"{API}/work-orders/{wo['id']}"
    me_tech = next(t for t in client.get(f"{API}/technicians", headers=mgr).json() if t["user_id"])
    # the technician cannot schedule or see unassigned work by default
    assert client.get(f"{API}/work-orders", headers=tech).json()["items"] == []
    r = client.post(
        f"{url}/transition", headers={**tech, "If-Match": f'"{wo["version"]}"'}, json={"to_status": "SCHEDULED"}
    )
    assert r.status_code == 403
    r = client.post(
        f"{url}/transition",
        headers={**mgr, "If-Match": f'"{wo["version"]}"'},
        json={"to_status": "SCHEDULED", "assigned_technician_id": me_tech["id"]},
    )
    assert r.status_code == 200, r.text
    wo = r.json()
    assert wo["technician_name"] == "Maintenance Technician"
    mine = client.get(f"{API}/work-orders", headers=tech).json()["items"]
    assert [w["id"] for w in mine] == [wo["id"]]
    assert client.get(url, headers=tech).json()["allowed_transitions"] == ["IN_PROGRESS"]
    # stale If-Match
    r = client.post(f"{url}/transition", headers={**tech, "If-Match": '"1"'}, json={"to_status": "IN_PROGRESS"})
    assert r.status_code == 412
    r = client.post(
        f"{url}/transition", headers={**tech, "If-Match": f'"{wo["version"]}"'}, json={"to_status": "IN_PROGRESS"}
    )
    assert r.status_code == 200
    wo = r.json()
    r = client.post(
        f"{url}/transition", headers={**tech, "If-Match": f'"{wo["version"]}"'}, json={"to_status": "COMPLETED"}
    )
    assert r.status_code == 422  # resolution notes required
    r = client.post(
        f"{url}/transition", headers={**tech, "If-Match": f'"{wo["version"]}"'}, json={"to_status": "CANCELLED"}
    )
    assert r.status_code == 403  # technicians cannot cancel
    r = client.post(
        f"{url}/transition",
        headers={**tech, "If-Match": f'"{wo["version"]}"'},
        json={
            "to_status": "COMPLETED",
            "resolution_notes": "Cleaned coolant filter, replaced fan.",
            "labor_hours": 1.5,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "COMPLETED" and r.json()["allowed_transitions"] == []


def test_audit_trail_is_complete_and_chain_verifies(
    flow: dict[str, Any], database: dict[str, str], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    rows = owner_exec(
        database,
        "SELECT actor_type, action FROM audit_events WHERE occurred_at > now() - interval '1 hour' ORDER BY id",
    )
    seen = {(a, b) for a, b in rows}
    for expected in [
        ("SYSTEM", "incident.open"),
        ("SYSTEM", "agent_run.create"),
        ("AGENT", "incident.update"),
        ("AGENT", "approval.request"),
        ("AGENT", "agent_run.complete"),
        ("USER", "approval.decide"),
        ("SYSTEM", "work_order.create"),
        ("SYSTEM", "approval.execute"),
        ("SYSTEM", "incident.update"),
        ("USER", "work_order.transition"),
    ]:
        assert expected in seen, expected
    r = client.get(f"{API}/audit-events/verify", headers=auth("auditor"))
    assert r.status_code == 200, r.text
    assert r.json()["intact"] is True, r.json()


def test_executive_sees_run_and_approval_but_cannot_decide(
    flow: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    h = auth("executive")
    approvals = client.get(f"{API}/approvals", headers=h, params={"incident_id": str(flow["incident_id"])}).json()
    assert len(approvals["items"]) == 1
    assert client.get(f"{API}/approvals", headers=h, params={"mine": "pending_my_decision"}).json()["items"] == []


def test_other_tenant_sees_nothing(flow: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]) -> None:
    h = auth("maintenance_manager", org="borealis-components")
    assert client.get(f"{API}/agent-runs", headers=h).json()["items"] == []
    assert client.get(f"{API}/approvals", headers=h).json()["items"] == []
    assert client.get(f"{API}/work-orders", headers=h).json()["items"] == []
    acme = auth("maintenance_manager")
    run_id = client.get(f"{API}/agent-runs", headers=acme).json()["items"][0]["id"]
    approval_id = client.get(f"{API}/approvals", headers=acme).json()["items"][0]["id"]
    assert client.get(f"{API}/agent-runs/{run_id}", headers=h).status_code == 404
    assert client.get(f"{API}/agent-runs/{run_id}/steps", headers=h).status_code == 404
    assert client.get(f"{API}/approvals/{approval_id}", headers=h).status_code == 404
    assert decide(client, h, approval_id).status_code == 404
