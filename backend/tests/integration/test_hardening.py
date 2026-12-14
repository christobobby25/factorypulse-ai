"""Milestone 9 hardening: notifications, dead-letter triage, rate limits, break-glass and agent usage."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from factorypulse.bus.postgres import PgConsumer, publish
from factorypulse.core.config import Settings
from factorypulse.core.db import set_tenant_context
from factorypulse.domain import notifications
from factorypulse.events.models import CloudEvent, IncidentChanged
from factorypulse.stream.runner import worker_sessionmaker
from tests.agent_support import decide, owner_exec, run_agents, run_executor
from tests.conftest import first_id

pytestmark = pytest.mark.db
API = "/api/v1"
ACME, BOREALIS, PLATFORM = "acme-precision", "borealis-components", "factorypulse-platform"
Auth = Callable[..., dict[str, str]]


@pytest.fixture(scope="module")
def orgs(database: dict[str, str], seeded: dict[str, Any]) -> dict[str, str]:
    return dict(owner_exec(database, "SELECT slug, id::text FROM organizations"))


def drain_notifications(settings: Settings) -> int:
    async def main() -> int:
        sm = worker_sessionmaker(settings)
        try:
            return await PgConsumer(sm, notifications.QUEUE, notifications.handle_event, base_backoff_s=0).drain()
        finally:
            await sm.kw["bind"].dispose()

    return asyncio.run(main())


def publish_event(settings: Settings, topic: str, event: CloudEvent, key: str) -> None:
    async def main() -> None:
        sm = worker_sessionmaker(settings)
        try:
            async with sm() as session, session.begin():
                await set_tenant_context(session, org_id=event.orgid, actor_type="SYSTEM")
                await publish(session, topic, event, key=key)
        finally:
            await sm.kw["bind"].dispose()

    asyncio.run(main())


def inbox(client: Any, h: dict[str, str], **params: Any) -> dict[str, Any]:
    r = client.get(f"{API}/notifications", headers=h, params=params)
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def kinds(page: dict[str, Any], resource_id: str) -> list[str]:
    return [n["kind"] for n in page["items"] if n["resource_id"] == resource_id]


# ------------------------------------------------------------------ notifications


def test_approval_lifecycle_notifies_approvers_requester_and_deciders(
    client: Any, auth: Auth, settings: Settings, database: dict[str, str]
) -> None:
    mgr, pm = auth("maintenance_manager"), auth("plant_manager")
    drain_notifications(settings)  # whatever earlier suites left behind
    machine = first_id(client, mgr, "machines")
    r = client.post(
        f"{API}/approvals",
        headers=mgr,
        json={
            "action_type": "MAINTENANCE_WORK_ORDER",
            "payload": {"machine_id": machine, "priority": "P3", "title": "Check coolant pump", "description": "M9"},
            "justification": "Notification test",
        },
    )
    assert r.status_code == 201, r.text
    approval = r.json()["id"]
    assert drain_notifications(settings) >= 1

    # Approvers hear about it; the requester does not (they cannot approve their own request).
    assert "APPROVAL_REQUESTED" in kinds(inbox(client, pm), approval)
    assert kinds(inbox(client, mgr), approval) == []
    # Other tenants see nothing.
    assert kinds(inbox(client, auth("org_admin", org=BOREALIS)), approval) == []

    assert decide(client, pm, approval).status_code == 200
    drain_notifications(settings)
    assert kinds(inbox(client, mgr), approval) == ["APPROVAL_DECIDED"]
    assert "APPROVAL_DECIDED" not in kinds(inbox(client, pm), approval)  # the decider knows already

    run_executor(settings)
    drain_notifications(settings)
    assert "ACTION_EXECUTED" in kinds(inbox(client, mgr), approval)
    assert "ACTION_EXECUTED" in kinds(inbox(client, pm), approval)

    # Redelivery writes nothing twice (one row per user, event and kind).
    before = owner_exec(database, "SELECT count(*) FROM notifications WHERE resource_id = %s", (approval,))[0][0]
    owner_exec(database, "UPDATE bus_messages SET status = 'PENDING', attempts = 0 WHERE queue = 'notifications'")
    drain_notifications(settings)
    after = owner_exec(database, "SELECT count(*) FROM notifications WHERE resource_id = %s", (approval,))[0][0]
    assert after == before


def test_serious_incidents_notify_once_per_severity(
    client: Any, auth: Auth, settings: Settings, orgs: dict[str, str], database: dict[str, str]
) -> None:
    line = owner_exec(
        database,
        """SELECT pl.id, d.factory_id, pl.scope_path::text FROM production_lines pl
           JOIN departments d ON d.id = pl.department_id
           WHERE pl.organization_id = %s ORDER BY pl.code LIMIT 1""",
        (orgs[ACME],),
    )[0]
    line_id, factory_id, path = line
    title = "Notification test incident"
    incident_id = owner_exec(
        database,
        """INSERT INTO incidents (id, organization_id, factory_id, line_id, correlation_key, title, severity,
                                 opened_at, last_anomaly_at, scope_path, category)
           VALUES (gen_random_uuid(), %s, %s, %s, 'test:notifications', %s, 'MEDIUM', now(), now(),
                   CAST(%s AS ltree), 'EQUIPMENT')
           RETURNING id""",
        (orgs[ACME], factory_id, line_id, title, path),
    )[0][0]
    owner_exec(database, "DELETE FROM notifications WHERE resource_id = %s", (incident_id,))

    def event(severity: str, kind: str = "opened") -> CloudEvent:
        data = IncidentChanged(
            incident_id=incident_id,
            factory_id=factory_id,
            line_id=line_id,
            severity=severity,
            status="OPEN",
            title=title,
            anomaly_ids=[],
            machine_ids=[],
        )
        return CloudEvent.wrap(
            data, type=f"com.factorypulse.incident.{kind}.v1", source="/tests", orgid=uuid.UUID(orgs[ACME])
        )

    for severity, kind in (("MEDIUM", "opened"), ("HIGH", "updated"), ("HIGH", "updated"), ("CRITICAL", "updated")):
        publish_event(settings, "incidents", event(severity, kind), key=f"incident:{incident_id}")
    drain_notifications(settings)

    sent = owner_exec(
        database,
        "SELECT user_id, severity FROM notifications WHERE resource_id = %s ORDER BY created_at",
        (incident_id,),
    )
    users = {u for u, _ in sent}
    assert users, "nobody holding incident:update was notified"
    # MEDIUM is not news; HIGH once; CRITICAL once more: two per user.
    assert sorted(s for _, s in sent) == sorted(["HIGH", "CRITICAL"] * len(users))
    page = inbox(client, auth("maintenance_manager"))
    assert {n["severity"] for n in page["items"] if n["resource_id"] == str(incident_id)} == {"HIGH", "CRITICAL"}
    owner_exec(database, "DELETE FROM notifications WHERE resource_id = %s", (incident_id,))
    owner_exec(database, "DELETE FROM incidents WHERE id = %s", (incident_id,))


def test_inbox_paging_and_mark_read(client: Any, auth: Auth) -> None:
    pm = auth("plant_manager")
    page = inbox(client, pm, limit=1)
    assert page["unread"] >= 1 and len(page["items"]) == 1
    if page["next_cursor"]:
        second = inbox(client, pm, limit=1, cursor=page["next_cursor"])
        assert second["items"][0]["id"] != page["items"][0]["id"]
    first = page["items"][0]["id"]
    r = client.post(f"{API}/notifications/read", headers=pm, json={"ids": [first]})
    assert r.status_code == 200, r.text
    assert r.json()["unread"] == page["unread"] - (1 if page["items"][0]["read_at"] is None else 0)
    assert all(n["id"] != first for n in inbox(client, pm, unread=True)["items"])
    # Someone else's notification ids are not theirs to mark.
    r = client.post(f"{API}/notifications/read", headers=auth("executive"), json={"ids": [first]})
    assert r.status_code == 200 and r.json()["updated"] == 0
    r = client.post(f"{API}/notifications/read", headers=pm, json={})
    assert r.status_code == 200 and r.json()["unread"] == 0
    assert inbox(client, pm)["unread"] == 0


# ------------------------------------------------------------------ dead-letter triage


@pytest.fixture
def dead(database: dict[str, str], orgs: dict[str, str]) -> Iterator[dict[str, int]]:
    seqs: dict[str, int] = {}
    for name, queue, org in (
        ("replay", "notifications", ACME),
        ("discard", "notifications", ACME),
        ("exec", "action-execution", ACME),
        ("other", "notifications", BOREALIS),
    ):
        seqs[name] = owner_exec(
            database,
            """INSERT INTO bus_messages (id, queue, message_key, type, organization_id, envelope, status, attempts,
                                         last_error)
               VALUES (gen_random_uuid(), %s, 'k', 'test.dead.v1', %s, '{"id": "x"}', 'DEAD', 5, 'boom')
               RETURNING seq""",
            (queue, orgs[org]),
        )[0][0]
    yield seqs
    owner_exec(database, "DELETE FROM bus_messages WHERE type = 'test.dead.v1'")


def test_dead_letter_triage(client: Any, auth: Auth, dead: dict[str, int], database: dict[str, str]) -> None:
    admin, auditor = auth("org_admin"), auth("auditor")
    listed = client.get(f"{API}/system/dead-letters", headers=admin, params={"limit": 200})
    assert listed.status_code == 200, listed.text
    seqs = {d["seq"] for d in listed.json()}
    assert {dead["replay"], dead["discard"], dead["exec"]} <= seqs and dead["other"] not in seqs
    only = client.get(f"{API}/system/dead-letters", headers=admin, params={"queue": "action-execution"}).json()
    assert {d["queue"] for d in only} == {"action-execution"}

    detail = client.get(f"{API}/system/dead-letters/{dead['replay']}", headers=auditor)
    assert detail.status_code == 200, detail.text
    assert detail.json()["replayable"] is True and detail.json()["last_error"] == "boom"
    exec_detail = client.get(f"{API}/system/dead-letters/{dead['exec']}", headers=admin).json()
    assert exec_detail["replayable"] is False and "approval" in exec_detail["replay_note"]

    # Another tenant's message does not exist here; auditors may look but not act.
    assert client.get(f"{API}/system/dead-letters/{dead['other']}", headers=admin).status_code == 404
    assert client.post(f"{API}/system/dead-letters/{dead['replay']}/replay", headers=auditor).status_code == 403
    assert client.post(f"{API}/system/dead-letters/{dead['other']}/replay", headers=admin).status_code == 404

    r = client.post(f"{API}/system/dead-letters/{dead['replay']}/replay", headers=admin)
    assert r.status_code == 200 and r.json() == {"seq": dead["replay"], "queue": "notifications", "action": "REPLAY"}
    status, attempts, replays = owner_exec(
        database, "SELECT status, attempts, replay_count FROM bus_messages WHERE seq = %s", (dead["replay"],)
    )[0]
    assert (status, attempts, replays) == ("PENDING", 0, 1)
    assert client.post(f"{API}/system/dead-letters/{dead['replay']}/replay", headers=admin).status_code in (404, 409)

    assert client.post(f"{API}/system/dead-letters/{dead['exec']}/replay", headers=admin).status_code == 409
    for name in ("discard", "exec"):
        r = client.post(f"{API}/system/dead-letters/{dead[name]}/discard", headers=admin)
        assert r.status_code == 200, r.text
    rows = owner_exec(
        database,
        "SELECT status, resolved_by IS NOT NULL FROM bus_messages WHERE seq IN (%s, %s)",
        (dead["discard"], dead["exec"]),
    )
    assert rows == [("DISCARDED", True), ("DISCARDED", True)]

    audit = client.get(f"{API}/audit-events", headers=auditor, params={"action": "dead_letter.*"}).json()["items"]
    actions = sorted(a["action"] for a in audit if a["details"].get("seq") in dead.values())
    assert actions == ["dead_letter.discard", "dead_letter.discard", "dead_letter.replay"]


# ------------------------------------------------------------------ rate limits


@pytest.fixture(scope="module")
def limited(settings: Settings) -> Iterator[Any]:
    """A second app with tight limits (the shared client runs with limits off)."""
    from fastapi.testclient import TestClient

    from factorypulse.api.app import create_app

    tight = settings.model_copy(
        update={
            "rate_limit_enabled": True,
            "rate_limit_user_read_rps": 1.0,
            "rate_limit_user_write_rps": 2.0,
            "rate_limit_burst_factor": 3.0,
            "rate_limit_agent_runs_per_minute": 2,
        }
    )
    app = create_app(tight)
    with TestClient(app) as c:
        c.app_state = app.state  # type: ignore[attr-defined]
        yield c


def _token(client: Any, user: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {client.app_state.dev_issuer.issue(oid=user['oid'], email=user['email'])}"}


def test_per_user_limit_returns_429_with_retry_after(limited: Any, user_of: Callable[..., dict[str, Any]]) -> None:
    h = _token(limited, user_of("quality_manager"))
    codes = [limited.get(f"{API}/me", headers=h) for _ in range(8)]
    refused = [r for r in codes if r.status_code == 429]
    assert codes[0].status_code == 200 and refused, [r.status_code for r in codes]
    r = refused[0]
    assert int(r.headers["Retry-After"]) >= 1
    assert r.headers["content-type"].startswith("application/problem+json") and r.json()["status"] == 429
    # Buckets are per user: someone else is unaffected.
    assert limited.get(f"{API}/me", headers=_token(limited, user_of("executive"))).status_code == 200
    # Probes are never limited.
    assert all(limited.get("/healthz").status_code == 200 for _ in range(5))


def test_agent_runs_are_limited_per_user_per_minute(
    limited: Any, user_of: Callable[..., dict[str, Any]], client: Any, auth: Auth, database: dict[str, str]
) -> None:
    user = user_of("production_manager")
    owner_exec(
        database,
        "DELETE FROM agent_runs WHERE initiated_by_user_id = %s",
        (user["user_id"],),
    )
    h = _token(limited, user)
    factory = next(r["scope_id"] for r in client.get(f"{API}/me", headers=auth("production_manager")).json()["roles"])
    body = {"question": "How is my factory doing?", "context": {"factory_id": factory}}
    keys = [str(uuid.uuid4()) for _ in range(3)]
    statuses = []
    for key in keys:
        r = limited.post(f"{API}/agent-runs", headers={**h, "Idempotency-Key": key}, json=body)
        statuses.append(r.status_code)
        if r.status_code == 429:
            assert int(r.headers["Retry-After"]) >= 1
    assert statuses[:2] == [202, 202] and statuses[2] == 429, statuses
    # Repeating an accepted request (same idempotency key) is not a new run.
    again = limited.post(f"{API}/agent-runs", headers={**h, "Idempotency-Key": keys[0]}, json=body)
    assert again.status_code in (200, 202), again.text


# ------------------------------------------------------------------ break-glass


REASON = "Customer support ticket: dashboards show no data for line 2"


@pytest.fixture(scope="module")
def session_id(client: Any, auth: Auth, orgs: dict[str, str], database: dict[str, str]) -> Iterator[str]:
    owner_exec(database, "DELETE FROM break_glass_sessions")
    r = client.post(
        f"{API}/platform/break-glass",
        headers=auth("platform_admin", PLATFORM),
        json={"organization_id": orgs[ACME], "reason": REASON, "ticket": "SUP-1042", "duration_minutes": 30},
    )
    assert r.status_code == 201, r.text
    assert r.json()["active"] is True and r.json()["ticket"] == "SUP-1042"
    yield r.json()["id"]
    owner_exec(database, "DELETE FROM break_glass_sessions")


def test_break_glass_start_rules(client: Any, auth: Auth, orgs: dict[str, str], session_id: str) -> None:
    platform = auth("platform_admin", PLATFORM)
    url = f"{API}/platform/break-glass"
    body = {"organization_id": orgs[BOREALIS], "reason": REASON, "ticket": "SUP-1"}
    assert client.post(url, headers=platform, json={**body, "reason": "too short"}).status_code == 422
    assert client.post(url, headers=platform, json={**body, "duration_minutes": 600}).status_code == 422
    assert client.post(url, headers=platform, json={**body, "organization_id": orgs[PLATFORM]}).status_code == 422
    assert client.post(url, headers=auth("org_admin"), json=body).status_code == 403
    # One open session per organization and admin.
    again = client.post(url, headers=platform, json={**body, "organization_id": orgs[ACME]})
    assert again.status_code == 409
    mine = client.get(url, headers=platform).json()
    assert [s["id"] for s in mine if s["active"]] == [session_id]


def test_break_glass_is_read_only_audited_and_visible_to_the_tenant(
    client: Any, auth: Auth, orgs: dict[str, str], session_id: str, database: dict[str, str]
) -> None:
    glass = {**auth("platform_admin", PLATFORM), "X-FP-Break-Glass": session_id}
    machines = client.get(f"{API}/machines", headers=glass)
    assert machines.status_code == 200 and machines.json()["items"]
    me = client.get(f"{API}/me", headers=glass)
    assert me.status_code == 200, me.text
    me_body = me.json()
    assert me_body["organization"]["id"] == orgs[ACME] and me_body["roles"] == []
    assert me_body["break_glass"]["session_id"] == session_id
    assert me_body["break_glass"]["home_organization_id"] == orgs[PLATFORM]
    perms = set(me_body["permissions"])
    assert "audit_event:read" in perms and "maintenance_work_order:create" not in perms
    assert client.get(f"{API}/me", headers=auth("platform_admin", PLATFORM)).json()["break_glass"] is None
    tenant_view = client.get(f"{API}/machines", headers=auth("auditor")).json()["items"]
    assert [m["id"] for m in machines.json()["items"]] == [m["id"] for m in tenant_view]
    # Auditor grants only: writes are refused.
    machine = machines.json()["items"][0]["id"]
    r = client.post(
        f"{API}/work-orders",
        headers=glass,
        json={"machine_id": machine, "priority": "P3", "title": "Should not exist", "description": "break-glass"},
    )
    assert r.status_code == 403
    # The header is for platform admins only.
    tenant_admin = {**auth("org_admin"), "X-FP-Break-Glass": session_id}
    assert client.get(f"{API}/machines", headers=tenant_admin).status_code == 403
    assert client.get(f"{API}/machines", headers={**glass, "X-FP-Break-Glass": "nope"}).status_code == 422

    # The tenant was told and sees the session; another tenant does not.
    admin = auth("org_admin")
    assert any(n["kind"] == "BREAK_GLASS" for n in inbox(client, admin)["items"])
    assert [s["id"] for s in client.get(f"{API}/break-glass-sessions", headers=admin).json()] == [session_id]
    assert client.get(f"{API}/break-glass-sessions", headers=auth("org_admin", org=BOREALIS)).json() == []

    acme_audit = owner_exec(
        database,
        """SELECT action, actor_type FROM audit_events
           WHERE organization_id = %s AND action LIKE 'break_glass.%%' ORDER BY occurred_at""",
        (orgs[ACME],),
    )
    assert ("break_glass.start", "PLATFORM_ADMIN") in acme_audit
    assert ("break_glass.access", "PLATFORM_ADMIN") in acme_audit
    assert any(
        a == "break_glass.start"
        for (a,) in owner_exec(
            database, "SELECT action FROM audit_events WHERE organization_id = %s", (orgs[PLATFORM],)
        )
    )
    verify = client.get(f"{API}/audit-events/verify", headers=auth("auditor"))
    assert verify.status_code == 200 and verify.json()["intact"] is True, verify.text


def test_tenant_can_end_break_glass(
    client: Any, auth: Auth, orgs: dict[str, str], session_id: str, database: dict[str, str]
) -> None:
    glass = {**auth("platform_admin", PLATFORM), "X-FP-Break-Glass": session_id}
    assert client.post(f"{API}/break-glass-sessions/{session_id}/end", headers=auth("executive")).status_code == 403
    other = auth("org_admin", org=BOREALIS)
    assert client.post(f"{API}/break-glass-sessions/{session_id}/end", headers=other).status_code == 404
    r = client.post(f"{API}/break-glass-sessions/{session_id}/end", headers=auth("org_admin"))
    assert r.status_code == 200 and r.json()["active"] is False
    assert client.get(f"{API}/machines", headers=glass).status_code == 403
    assert client.post(f"{API}/break-glass-sessions/{session_id}/end", headers=auth("org_admin")).status_code == 409

    # An expired session no longer opens anything either.
    platform_user = owner_exec(database, "SELECT user_id FROM break_glass_sessions WHERE id = %s", (session_id,))[0][0]
    expired = owner_exec(
        database,
        """INSERT INTO break_glass_sessions (id, organization_id, user_id, reason, ticket, started_at, expires_at)
           VALUES (gen_random_uuid(), %s, %s, %s, 'SUP-2', now() - interval '2 hours', now() - interval '1 hour')
           RETURNING id::text""",
        (orgs[ACME], platform_user, REASON),
    )[0][0]
    stale = {**auth("platform_admin", PLATFORM), "X-FP-Break-Glass": expired}
    assert client.get(f"{API}/machines", headers=stale).status_code == 403


# ------------------------------------------------------------------ usage


def test_agent_usage_is_scoped(client: Any, auth: Auth, settings: Settings, database: dict[str, str]) -> None:
    run_agents(settings)  # settle anything queued by the tests above
    admin = auth("org_admin")
    r = client.get(f"{API}/agent-runs/usage", headers=admin, params={"days": 7})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["days"] == 7 and len(body["daily"]) == 7
    acme_runs = owner_exec(
        database,
        """SELECT count(*) FROM agent_runs r JOIN organizations o ON o.id = r.organization_id
           WHERE o.slug = %s AND r.parent_run_id IS NULL AND r.queued_at >= %s""",
        (ACME, body["since"]),
    )[0][0]
    assert body["totals"]["runs"] == acme_runs
    assert sum(d["runs"] for d in body["daily"]) == acme_runs
    assert body["budget"] is not None and body["budget"]["tokens_per_day"] > 0

    other = client.get(f"{API}/agent-runs/usage", headers=auth("org_admin", org=BOREALIS)).json()
    borealis_runs = owner_exec(
        database,
        """SELECT count(*) FROM agent_runs r JOIN organizations o ON o.id = r.organization_id
           WHERE o.slug = %s AND r.parent_run_id IS NULL AND r.queued_at >= %s""",
        (BOREALIS, other["since"]),
    )[0][0]
    assert other["totals"]["runs"] == borealis_runs
    assert client.get(f"{API}/agent-runs/usage", headers=admin, params={"days": 0}).status_code == 422
