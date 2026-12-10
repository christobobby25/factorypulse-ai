"""Separation of duties and approval state rules (doc 03 §5), through the API *and* directly in the database."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

import psycopg
import pytest

from factorypulse.core.config import Settings
from factorypulse.simulator.scenarios import Kind
from tests.agent_support import (
    clean,
    decide,
    libpq,
    line_fleet,
    make_incident,
    owner_exec,
    run_agents,
    run_executor,
    run_expiry,
)

pytestmark = pytest.mark.db
API = "/api/v1"


@pytest.fixture(scope="module")
def world(
    database: dict[str, str], settings: Settings, client: Any, auth: Callable[..., dict[str, str]]
) -> dict[str, Any]:
    """A CRITICAL fault on a class-A CNC, investigated on request by the maintenance manager."""
    clean(database)
    line = next(r["scope_id"] for r in client.get(f"{API}/me", headers=auth("maintenance_technician")).json()["roles"])
    fleet = line_fleet(database, line)
    cnc = fleet[1]  # JOL01-01-02, criticality A
    incident_id = make_incident(database, fleet, cnc, Kind.SUDDEN_FAILURE, onset_s=420, duration_s=600)
    owner_exec(database, "DELETE FROM bus_messages WHERE queue = 'agent-tasks'")  # no automatic run
    r = client.post(f"{API}/incidents/{incident_id}/investigate", headers=auth("maintenance_manager"))
    assert r.status_code == 202, r.text
    again = client.post(f"{API}/incidents/{incident_id}/investigate", headers=auth("maintenance_manager"))
    assert again.json()["id"] == r.json()["id"]  # double click → same run
    run_agents(settings)
    return {"incident_id": incident_id, "run_id": r.json()["id"], "cnc": cnc.info.machine_id, "fleet": fleet}


def _approvals(client: Any, h: dict[str, str], **params: Any) -> list[dict[str, Any]]:
    return client.get(f"{API}/approvals", headers=h, params=params).json()["items"]  # type: ignore[no-any-return]


def test_user_initiated_run_proposes_high_risk_actions(
    world: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    h = auth("maintenance_manager")
    run = client.get(f"{API}/agent-runs/{world['run_id']}", headers=h).json()
    assert run["status"] == "SUCCEEDED", run["error"]
    assert run["trigger"] == "USER" and run["initiated_by_name"] == "Maintenance Manager"
    items = _approvals(client, h, agent_run_id=world["run_id"])
    assert {a["action_type"] for a in items} == {"MAINTENANCE_WORK_ORDER", "MACHINE_SHUTDOWN"}
    assert {a["risk_level"] for a in items} == {"HIGH"}
    wo = next(a for a in items if a["action_type"] == "MAINTENANCE_WORK_ORDER")
    assert wo["payload"]["priority"] == "P1"


def test_initiator_cannot_approve_what_their_run_proposed(
    world: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]], database: dict[str, str]
) -> None:
    mgr = auth("maintenance_manager")
    wo = next(
        a for a in _approvals(client, mgr, agent_run_id=world["run_id"]) if a["action_type"] == "MAINTENANCE_WORK_ORDER"
    )
    detail = client.get(f"{API}/approvals/{wo['id']}", headers=mgr).json()
    assert detail["can_decide"] is False
    assert "initiated the agent run" in detail["cannot_decide_reason"]
    assert wo["id"] not in {a["id"] for a in _approvals(client, mgr, mine="pending_my_decision")}
    r = decide(client, mgr, wo["id"])
    assert r.status_code == 409
    assert r.json()["type"].endswith("/separation-of-duties")
    denied = owner_exec(
        database,
        "SELECT count(*) FROM audit_events WHERE resource_id = %s AND outcome = 'DENIED'",
        (wo["id"],),
    )
    assert denied[0][0] >= 1

    # the database refuses it too, even if the API check were bypassed
    org, initiator = owner_exec(
        database, "SELECT organization_id, initiating_user_id FROM approval_requests WHERE id = %s", (wo["id"],)
    )[0]
    with psycopg.connect(libpq(database["app"])) as conn:
        conn.execute("SELECT set_config('app.org_id', %s, true)", (str(org),))
        with pytest.raises(psycopg.errors.CheckViolation, match="separation of duties"):
            conn.execute(
                "INSERT INTO approval_decisions (id, organization_id, approval_request_id, decided_by_user_id, "
                "decision) VALUES (%s, %s, %s, %s, 'APPROVE')",
                (uuid.uuid4(), org, wo["id"], initiator),
            )

    # a different approver with the right permission and scope may approve
    pm = auth("plant_manager")
    r = decide(client, pm, wo["id"], comment="Approved: replace the drive.")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED"
    # decided requests cannot be decided again
    assert decide(client, pm, wo["id"]).status_code == 409


def test_requester_cannot_approve_own_request(
    world: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    mgr, pm = auth("maintenance_manager"), auth("plant_manager")
    machine = world["fleet"][3].info.machine_id
    r = client.post(
        f"{API}/approvals",
        headers=mgr,
        json={
            "action_type": "MAINTENANCE_WORK_ORDER",
            "payload": {"machine_id": str(machine), "priority": "P3", "title": "Lubricate joints", "description": "PM"},
            "justification": "Scheduled lubrication",
        },
    )
    assert r.status_code == 201, r.text
    request_id = r.json()["id"]
    assert r.json()["requested_by_user_id"] is not None
    r = decide(client, mgr, request_id)
    assert r.status_code == 409 and "requested this action" in r.json()["detail"]
    # requester may cancel; someone else may not
    etag = client.get(f"{API}/approvals/{request_id}", headers=mgr).headers["ETag"]
    assert client.post(f"{API}/approvals/{request_id}/cancel", headers={**pm, "If-Match": etag}).status_code == 403
    r = client.post(f"{API}/approvals/{request_id}/cancel", headers={**mgr, "If-Match": etag})
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED"


def test_requesters_without_approval_rights_go_through_approval(
    world: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]], settings: Settings
) -> None:
    prod, mgr = auth("production_manager"), auth("maintenance_manager")
    machine = world["fleet"][4].info.machine_id
    body = {"machine_id": str(machine), "priority": "P2", "title": "Gripper misaligned", "description": "Drops parts"}
    r = client.post(f"{API}/work-orders", headers=prod, json=body)
    assert r.status_code == 202, r.text
    request_id = r.json()["id"]
    assert r.json()["status"] == "PENDING"
    r = decide(client, mgr, request_id)
    assert r.status_code == 200 and r.json()["status"] == "APPROVED"
    assert run_executor(settings) >= 1
    detail = client.get(f"{API}/approvals/{request_id}", headers=mgr).json()
    assert detail["status"] == "EXECUTED" and detail["work_order_id"]
    # managers with approval rights create directly
    r = client.post(f"{API}/work-orders", headers=mgr, json={**body, "title": "Second gripper check"})
    assert r.status_code == 201 and r.json()["status"] == "APPROVED"
    # roles without the permission cannot request at all
    assert client.post(f"{API}/work-orders", headers=auth("executive"), json=body).status_code == 403


def test_expired_requests_cannot_be_approved(
    world: dict[str, Any],
    client: Any,
    auth: Callable[..., dict[str, str]],
    settings: Settings,
    database: dict[str, str],
) -> None:
    pm, mgr = auth("plant_manager"), auth("maintenance_manager")
    r = client.post(
        f"{API}/approvals",
        headers=pm,
        json={
            "action_type": "MACHINE_SHUTDOWN",
            "payload": {"machine_id": str(world["fleet"][5].info.machine_id), "reason": "Door interlock faulty"},
            "justification": "Safety",
        },
    )
    assert r.status_code == 201, r.text
    request_id = r.json()["id"]
    owner_exec(
        database, "UPDATE approval_requests SET expires_at = now() - interval '1 second' WHERE id = %s", (request_id,)
    )
    r = decide(client, mgr, request_id)
    assert r.status_code == 409 and "expired" in r.json()["detail"]
    assert run_expiry(settings) >= 1
    assert client.get(f"{API}/approvals/{request_id}", headers=mgr).json()["status"] == "EXPIRED"
    assert (
        owner_exec(
            database,
            "SELECT count(*) FROM audit_events WHERE action = 'approval.expire' AND resource_id = %s",
            (request_id,),
        )[0][0]
        == 1
    )


def test_scope_and_role_limits(world: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]) -> None:
    # a plant manager of another factory raises a request there; factory-0 managers cannot see it
    pm2 = auth("plant_manager", nth=1)
    other_factory_machine = client.get(f"{API}/machines", headers=pm2, params={"limit": 1}).json()["items"][0]["id"]
    r = client.post(
        f"{API}/approvals",
        headers=pm2,
        json={
            "action_type": "MAINTENANCE_WORK_ORDER",
            "payload": {"machine_id": other_factory_machine, "priority": "P3", "title": "Inspect", "description": "x"},
            "justification": "Routine",
        },
    )
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert client.get(f"{API}/approvals/{rid}", headers=auth("maintenance_manager")).status_code == 404
    assert decide(client, auth("maintenance_manager"), rid).status_code == 404
    # visible but not permitted: the auditor reads everything and decides nothing
    auditor = auth("auditor")
    assert client.get(f"{API}/approvals/{rid}", headers=auditor).status_code == 200
    assert decide(client, auditor, rid).status_code == 403
    # every action type validates its own payload (a machine id is not a purchase request)
    r = client.post(
        f"{API}/approvals",
        headers=pm2,
        json={
            "action_type": "PURCHASE_REQUEST",
            "payload": {"machine_id": other_factory_machine},
            "justification": "Routine check",
        },
    )
    assert r.status_code == 422 and r.json()["detail"] == "Invalid payload", r.json()


def test_decision_endpoint_requires_preconditions(
    world: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    pm = auth("plant_manager")
    shutdown = next(
        a for a in _approvals(client, pm, agent_run_id=world["run_id"]) if a["action_type"] == "MACHINE_SHUTDOWN"
    )
    url = f"{API}/approvals/{shutdown['id']}/decision"
    body = {"decision": "REJECT", "comment": "Machine already stopped; not needed."}
    assert client.post(url, headers={**pm, "Idempotency-Key": "k1"}, json=body).status_code == 428
    assert client.post(url, headers={**pm, "If-Match": '"1"'}, json=body).status_code == 422
    assert client.post(url, headers={**pm, "If-Match": '"99"', "Idempotency-Key": "k2"}, json=body).status_code == 412
    r = client.post(url, headers={**pm, "If-Match": '"1"', "Idempotency-Key": "k3"}, json=body)
    assert r.status_code == 200 and r.json()["status"] == "REJECTED"


def test_failed_execution_can_be_retried(
    world: dict[str, Any],
    client: Any,
    auth: Callable[..., dict[str, str]],
    settings: Settings,
    database: dict[str, str],
) -> None:
    pm, mgr = auth("plant_manager"), auth("maintenance_manager")
    machine = world["fleet"][6].info.machine_id
    r = client.post(
        f"{API}/approvals",
        headers=mgr,
        json={
            "action_type": "MAINTENANCE_WORK_ORDER",
            "payload": {"machine_id": str(machine), "priority": "P3", "title": "Check axis", "description": "x"},
            "justification": "Routine check",
        },
    )
    rid = r.json()["id"]
    assert decide(client, pm, rid).json()["status"] == "APPROVED"
    owner_exec(database, "UPDATE machines SET archived_at = now() WHERE id = %s", (machine,))
    try:
        run_executor(settings)
        detail = client.get(f"{API}/approvals/{rid}", headers=pm).json()
        assert detail["status"] == "EXECUTION_FAILED"
        assert detail["execution_result"]["error"] == "machine is archived"
    finally:
        owner_exec(database, "UPDATE machines SET archived_at = NULL WHERE id = %s", (machine,))
    etag = client.get(f"{API}/approvals/{rid}", headers=pm).headers["ETag"]
    r = client.post(f"{API}/approvals/{rid}/retry-execution", headers={**pm, "If-Match": etag})
    assert r.status_code == 200 and r.json()["status"] == "APPROVED"
    run_executor(settings)
    assert client.get(f"{API}/approvals/{rid}", headers=pm).json()["status"] == "EXECUTED"


def test_database_enforces_state_machine_and_agent_ceiling(world: dict[str, Any], database: dict[str, str]) -> None:
    pending = owner_exec(database, "SELECT id FROM approval_requests WHERE status = 'PENDING' LIMIT 1")
    if pending:
        with pytest.raises(psycopg.errors.CheckViolation, match="invalid approval transition"):
            owner_exec(database, "UPDATE approval_requests SET status = 'EXECUTED' WHERE id = %s", (pending[0][0],))
        with pytest.raises(psycopg.errors.CheckViolation, match="requires 1 approvals"):
            owner_exec(database, "UPDATE approval_requests SET status = 'APPROVED' WHERE id = %s", (pending[0][0],))
    org = owner_exec(database, "SELECT id FROM organizations WHERE slug = 'acme-precision'")[0][0]
    for perm in ("maintenance_work_order:approve", "asset:delete", "role_assignment:create", "audit_event:read"):
        with pytest.raises(psycopg.errors.CheckViolation):
            owner_exec(
                database,
                "INSERT INTO agent_principals (id, organization_id, agent_key, display_name, allowed_permissions) "
                "VALUES (%s, %s, %s, 'x', %s)",
                (uuid.uuid4(), org, f"evil-{perm}", ["telemetry:read", perm]),
            )
    decided = owner_exec(database, "SELECT id FROM approval_decisions LIMIT 1")
    with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
        owner_exec(database, "UPDATE approval_decisions SET decision = 'REJECT' WHERE id = %s", (decided[0][0],))


def test_agents_cannot_decide(world: dict[str, Any], settings: Settings, database: dict[str, str]) -> None:
    from factorypulse.authz.engine import ActorType, Principal
    from factorypulse.core.db import Database
    from factorypulse.core.errors import ForbiddenError
    from factorypulse.domain import approvals
    from factorypulse.domain.context import Ctx

    rid, org, path = owner_exec(
        database, "SELECT id, organization_id, scope_path::text FROM approval_requests WHERE status='PENDING' LIMIT 1"
    )[0]
    # even an agent principal (wrongly) holding the approve permission is refused: agents are not people
    agent = Principal(
        user_id=uuid.uuid4(),
        org_id=org,
        actor_type=ActorType.AGENT,
        direct_grants=(
            ("approval_request:read", path, None),
            ("maintenance_work_order:approve", path, None),
            ("machine_shutdown:approve", path, None),
        ),
    )

    async def attempt() -> None:
        db = Database(settings)
        try:
            async with db.transaction(org_id=org, actor_type="AGENT") as session:
                ctx = Ctx(db=db, session=session, principal=agent)
                with pytest.raises(ForbiddenError, match="Only people"):
                    await approvals.decide(ctx, rid, approvals.DecisionIn(decision="APPROVE"), 1)
        finally:
            await db.dispose()

    asyncio.run(attempt())
