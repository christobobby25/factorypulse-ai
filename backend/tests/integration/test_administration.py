"""Administration (M8): simulator control and its runner, system monitoring, technicians, audit log additions."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from factorypulse.core.config import Settings
from factorypulse.events.models import MachineTelemetry
from factorypulse.simulator.runner import SimulatorRunner
from tests.agent_support import owner_exec

pytestmark = pytest.mark.db
API = "/api/v1"
Auth = Callable[..., dict[str, str]]
ACME, BOREALIS = "acme-precision", "borealis-components"


@pytest.fixture(autouse=True)
def no_runs(database: dict[str, str]) -> Iterator[None]:
    owner_exec(database, "DELETE FROM simulator_runs")
    yield
    owner_exec(database, "DELETE FROM simulator_runs")


def _factory(client: Any, h: dict[str, str]) -> dict[str, Any]:
    return client.get(f"{API}/factories", headers=h, params={"limit": 1}).json()["items"][0]  # type: ignore[no-any-return]


def _start(client: Any, h: dict[str, str], **body: Any) -> Any:
    return client.post(f"{API}/simulator/runs", headers=h, json={"scenario": "healthy", **body})


class ListTransport:
    """Collects messages instead of sending them; can ask for a stop after the first batch."""

    def __init__(self, on_first_send: Callable[[], None] | None = None) -> None:
        self.messages: list[MachineTelemetry] = []
        self.on_first_send = on_first_send

    async def send(self, messages: list[MachineTelemetry]) -> None:
        if not self.messages and self.on_first_send:
            self.on_first_send()
        self.messages.extend(messages)

    async def close(self) -> None:
        return None


def _runner(settings: Settings, transport: ListTransport) -> SimulatorRunner:
    # A clock that jumps 10 s per call: the run never waits for real time, and reports progress often.
    ticks = itertools.count(step=10)
    return SimulatorRunner(settings, transport_factory=lambda: transport, clock=lambda: float(next(ticks)))


# ------------------------------------------------------------------ simulator control


def test_scenarios_and_permissions(client: Any, auth: Auth) -> None:
    r = client.get(f"{API}/simulator/scenarios", headers=auth("data_analyst"))
    assert r.status_code == 200
    assert {s["key"] for s in r.json()} >= {"healthy", "overheating", "mixed"}
    assert client.get(f"{API}/simulator/scenarios", headers=auth("executive")).status_code == 403
    # Read is not execute: the data analyst may watch runs but not start them.
    assert _start(client, auth("data_analyst")).status_code == 403
    assert client.get(f"{API}/simulator/runs", headers=auth("executive")).json()["items"] == []


def test_start_one_at_a_time_and_stop(client: Any, auth: Auth) -> None:
    h = auth("org_admin")
    factory = _factory(client, h)
    r = _start(client, h, factory_id=factory["id"], duration_s=120, line_limit=1)
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["status"] == "QUEUED" and run["factory_code"] == factory["code"]
    assert run["requested_by_name"]
    second = _start(client, h)
    assert second.status_code == 409 and "already" in second.json()["detail"]
    assert _start(client, h, scenario="no_such_scenario").status_code in (404, 409)

    listed = client.get(f"{API}/simulator/runs", headers=auth("data_analyst")).json()["items"]
    assert [x["id"] for x in listed] == [run["id"]]

    stopped = client.post(f"{API}/simulator/runs/{run['id']}/stop", headers=h)
    assert stopped.status_code == 200 and stopped.json()["status"] == "STOPPED"
    assert client.post(f"{API}/simulator/runs/{run['id']}/stop", headers=h).status_code == 409
    assert _start(client, h, duration_s=60).status_code == 201  # the slot is free again

    actions = [
        e["action"]
        for e in client.get(f"{API}/audit-events", headers=h, params={"action": "simulator.*"}).json()["items"]
    ]
    assert actions.count("simulator.start") >= 2 and "simulator.stop" in actions


def test_validation(client: Any, auth: Auth) -> None:
    h = auth("org_admin")
    assert _start(client, h, duration_s=10).status_code == 422
    assert _start(client, h, speed=10).status_code == 422  # real time only: no speed parameter


def test_runs_are_isolated(client: Any, auth: Auth) -> None:
    run = _start(client, auth("org_admin")).json()
    b = auth("org_admin", org=BOREALIS)
    assert client.get(f"{API}/simulator/runs/{run['id']}", headers=b).status_code == 404
    assert client.post(f"{API}/simulator/runs/{run['id']}/stop", headers=b).status_code == 404
    assert client.get(f"{API}/simulator/runs", headers=b).json()["items"] == []
    # One active run per organization, not per platform: Borealis may start its own.
    assert _start(client, b).status_code == 201
    foreign_factory = _factory(client, auth("org_admin"))
    assert _start(client, b, factory_id=foreign_factory["id"]).status_code in (404, 409)


def test_runner_streams_the_scoped_fleet(client: Any, auth: Auth, settings: Settings) -> None:
    h = auth("org_admin")
    factory = _factory(client, h)
    run = _start(client, h, factory_id=factory["id"], duration_s=60, line_limit=1).json()
    transport = ListTransport()
    runner = _runner(settings, transport)
    assert asyncio.run(runner.run_one()) is True
    done = client.get(f"{API}/simulator/runs/{run['id']}", headers=h).json()
    assert done["status"] == "COMPLETED", done
    machines = {m.machine_id for m in transport.messages}
    assert done["machines"] == len(machines) > 0
    assert done["messages_sent"] == len(transport.messages) == 60 * len(machines)
    assert {str(m.factory_id) for m in transport.messages} == {factory["id"]}
    assert {str(m.org_id) for m in transport.messages} == {
        client.get(f"{API}/me", headers=h).json()["organization"]["id"]
    }
    assert asyncio.run(_runner(settings, ListTransport()).run_one()) is False  # nothing left to claim


def test_runner_stops_on_request(client: Any, auth: Auth, settings: Settings, database: dict[str, str]) -> None:
    h = auth("org_admin")
    run = _start(client, h, duration_s=600, line_limit=1).json()

    def request_stop() -> None:
        owner_exec(database, "UPDATE simulator_runs SET status = 'STOPPING' WHERE id = %s", (run["id"],))

    transport = ListTransport(on_first_send=request_stop)
    asyncio.run(_runner(settings, transport).run_one())
    done = client.get(f"{API}/simulator/runs/{run['id']}", headers=h).json()
    assert done["status"] == "STOPPED" and done["error"] is None
    assert 0 < done["simulated_s"] < 600


def test_abandoned_run_fails_instead_of_restarting(
    client: Any, auth: Auth, settings: Settings, database: dict[str, str]
) -> None:
    run = _start(client, auth("org_admin")).json()
    owner_exec(
        database,
        "UPDATE simulator_runs SET status = 'RUNNING', heartbeat_at = now() - interval '10 minutes' WHERE id = %s",
        (run["id"],),
    )
    assert asyncio.run(_runner(settings, ListTransport()).run_one()) is False
    done = client.get(f"{API}/simulator/runs/{run['id']}", headers=auth("org_admin")).json()
    assert done["status"] == "FAILED" and "not restarted" in done["error"]


# ------------------------------------------------------------------ system monitoring


@pytest.fixture
def bus_rows(database: dict[str, str]) -> Iterator[dict[str, str]]:
    orgs = dict(
        owner_exec(database, "SELECT slug, id::text FROM organizations WHERE slug IN (%s, %s)", (ACME, BOREALIS))
    )
    for slug, error in ((ACME, "acme-only failure"), (BOREALIS, "borealis-only failure")):
        owner_exec(
            database,
            """INSERT INTO bus_messages (id, queue, message_key, type, organization_id, envelope, status, attempts,
                                         last_error)
               VALUES (gen_random_uuid(), 'correlator', 'k', 'test.dead.v1', %s, '{}', 'DEAD', 5, %s)""",
            (orgs[slug], error),
        )
    owner_exec(
        database,
        """INSERT INTO worker_heartbeats (worker, instance, started_at, last_seen_at) VALUES
           ('correlator', 'test:1', now(), now()), ('agent', 'test:2', now(), now() - interval '10 minutes')
           ON CONFLICT (worker, instance) DO UPDATE SET last_seen_at = EXCLUDED.last_seen_at""",
    )
    yield orgs
    owner_exec(database, "DELETE FROM bus_messages WHERE type = 'test.dead.v1'")
    owner_exec(database, "DELETE FROM worker_heartbeats WHERE instance LIKE 'test:%'")


def test_health_shows_only_the_tenants_messages(client: Any, auth: Auth, bus_rows: dict[str, str]) -> None:
    r = client.get(f"{API}/system/health", headers=auth("org_admin"))
    assert r.status_code == 200, r.text
    body = r.json()
    errors = {d["last_error"] for d in body["dead_letters"]}
    assert "acme-only failure" in errors and "borealis-only failure" not in errors
    correlator = next(q for q in body["queues"] if q["queue"] == "correlator")
    assert correlator["dead"] >= 1
    workers = {w["worker"]: w for w in body["workers"]}
    assert workers["correlator"]["status"] == "up"
    assert workers["agent"]["status"] in ("stale", "up")  # another live agent process may also be reporting
    assert {c["name"] for c in body["components"]} >= {"database", "workers", "queues", "telemetry", "agents"}
    assert body["status"] in ("degraded", "down")  # a dead letter and missing workers degrade it
    b = client.get(f"{API}/system/health", headers=auth("org_admin", org=BOREALIS)).json()
    assert {d["last_error"] for d in b["dead_letters"]} >= {"borealis-only failure"}
    assert "acme-only failure" not in {d["last_error"] for d in b["dead_letters"]}


def test_monitoring_permissions(client: Any, auth: Auth) -> None:
    for role, expected in (("org_admin", 200), ("data_analyst", 200), ("auditor", 200), ("executive", 403)):
        assert client.get(f"{API}/system/health", headers=auth(role)).status_code == expected, role
        assert client.get(f"{API}/system/metrics/summary", headers=auth(role)).status_code == expected, role


def test_metrics_summary(client: Any, auth: Auth) -> None:
    h = auth("org_admin")
    _start(client, h)
    body = client.get(f"{API}/system/metrics/summary", headers=h, params={"hours": 6}).json()
    assert len(body["hourly"]) == 6
    assert body["simulator_runs"] >= 1 and body["audit_events"] >= 1
    assert client.get(f"{API}/system/metrics/summary", headers=h, params={"hours": 500}).status_code == 422


# ------------------------------------------------------------------ technicians and audit


def test_technician_administration(client: Any, auth: Auth) -> None:
    mm = auth("maintenance_manager")
    tech = client.get(f"{API}/technicians", headers=mm).json()[0]
    try:
        r = client.patch(
            f"{API}/technicians/{tech['id']}", headers=mm, json={"available": False, "skills": ["hydraulics", " cnc"]}
        )
        assert r.status_code == 200, r.text
        assert r.json()["available"] is False and r.json()["skills"] == ["CNC", "HYDRAULICS"]
        assert client.patch(f"{API}/technicians/{tech['id']}", headers=mm, json={"shift": "LATE"}).status_code == 422
        assert client.patch(
            f"{API}/technicians/{tech['id']}", headers=auth("maintenance_technician"), json={}
        ).status_code in (403, 404)
        assert (
            client.patch(
                f"{API}/technicians/{tech['id']}", headers=auth("org_admin", org=BOREALIS), json={"available": True}
            ).status_code
            == 404
        )
        events = client.get(
            f"{API}/audit-events",
            headers=auth("auditor"),
            params={"resource_id": tech["id"], "action": "technician.update"},
        ).json()["items"]
        assert events[0]["action"] == "technician.update" and events[0]["actor_name"]
    finally:
        client.patch(
            f"{API}/technicians/{tech['id']}",
            headers=mm,
            json={"available": tech["available"], "skills": tech["skills"]},
        )


def test_audit_prefix_filter_and_actor_names(client: Any, auth: Auth) -> None:
    _start(client, auth("org_admin"))
    items = client.get(f"{API}/audit-events", headers=auth("auditor"), params={"action": "simulator.*"}).json()["items"]
    assert items and all(e["action"].startswith("simulator.") for e in items)
    assert all(e["actor_name"] for e in items)
    exact = client.get(f"{API}/audit-events", headers=auth("auditor"), params={"action": "simulator."}).json()["items"]
    assert exact == []  # without the * it is an exact match
