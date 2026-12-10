"""Operations API: machine state, telemetry, anomalies, incidents, with tenancy, scope and role rules."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.simulator.scenarios import Injection, Kind
from tests.streaming_support import CLEAN_SQL, run, seeded_fleet, simulate

pytestmark = pytest.mark.db
START = datetime(2026, 10, 1, 6, 0, tzinfo=UTC)
API = "/api/v1"


@pytest.fixture(scope="module")
def world(
    database: dict[str, str], seeded: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> dict[str, Any]:
    """Faults on the technician's line and in a second factory, 4 minutes of telemetry, correlated."""
    tech_line = next(
        r["scope_id"] for r in client.get(f"{API}/me", headers=auth("maintenance_technician")).json()["roles"]
    )
    fleet = seeded_fleet(database["owner"])
    with psycopg.connect(database["owner"].replace("postgresql+psycopg://", "postgresql://")) as conn:
        for sql in CLEAN_SQL:
            conn.execute(sql)
    on_line = [m for m in fleet if str(m.info.line_id) == tech_line]
    factory0 = on_line[0].info.factory_id
    elsewhere = next(m for m in fleet if m.info.factory_id != factory0)
    same_factory_other_line = next(
        m for m in fleet if m.info.factory_id == factory0 and str(m.info.line_id) != tech_line
    )
    target, other = on_line[0], elsewhere
    injections = [
        Injection(Kind.SUDDEN_FAILURE, 60, 600, [target.info.machine_id]),
        Injection(Kind.SUDDEN_FAILURE, 60, 600, [other.info.machine_id]),
        Injection(Kind.SUDDEN_FAILURE, 70, 600, [same_factory_other_line.info.machine_id]),
    ]

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        await simulate(sm, fleet, injections, 240, start=START, store_all=True, correlate=True)

    run(database["worker"], body)
    return {
        "fleet": fleet,
        "tech_line": tech_line,
        "target": target.info.machine_id,
        "other_factory_machine": other.info.machine_id,
        "same_factory_other_line": same_factory_other_line.info.machine_id,
        "factory0": factory0,
    }


def _anomaly_for(client: Any, h: dict[str, str], machine_id: uuid.UUID) -> dict[str, Any]:
    r = client.get(f"{API}/anomalies", headers=h, params={"machine_id": str(machine_id)})
    assert r.status_code == 200, r.text
    (item,) = r.json()["items"]
    return item  # type: ignore[no-any-return]


# ------------------------------------------------------------------ machine state


def test_machine_states_are_scoped(client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]) -> None:
    org = client.get(f"{API}/machine-states", headers=auth("org_admin"), params={"limit": 200}).json()["items"]
    assert len(org) == len(world["fleet"])
    tech = client.get(f"{API}/machine-states", headers=auth("maintenance_technician"), params={"limit": 200})
    items = tech.json()["items"]
    assert len(items) == 10 and {i["line_id"] for i in items} == {world["tech_line"]}
    faulted = client.get(f"{API}/machine-states", headers=auth("org_admin"), params={"state": "FAULT"}).json()
    assert {i["machine_id"] for i in faulted["items"]} == {
        str(world[k]) for k in ("target", "other_factory_machine", "same_factory_other_line")
    }
    assert all(i["health_score"] < 100 and i["active_anomalies"] == 1 for i in faulted["items"])


def test_machine_state_pagination(client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]) -> None:
    h = auth("org_admin")
    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": 7, **({"cursor": cursor} if cursor else {})}
        page = client.get(f"{API}/machine-states", headers=h, params=params).json()
        seen += [i["machine_id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == len(world["fleet"])


def test_machine_state_permission_and_scope(
    client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]
) -> None:
    target = world["target"]
    assert (
        client.get(f"{API}/machines/{target}/state", headers=auth("maintenance_technician")).json()["state"] == "FAULT"
    )
    # Outside the technician's line: the machine itself is invisible -> 404.
    r = client.get(f"{API}/machines/{world['same_factory_other_line']}/state", headers=auth("maintenance_technician"))
    assert r.status_code == 404
    # Supply chain sees machines (asset:read) but has no telemetry:read -> 403, and an empty list.
    assert client.get(f"{API}/machines/{target}/state", headers=auth("supply_chain_manager")).status_code == 403
    assert client.get(f"{API}/machine-states", headers=auth("supply_chain_manager")).json()["items"] == []
    # Another tenant: 404, never 403.
    assert (
        client.get(f"{API}/machines/{target}/state", headers=auth("org_admin", org="borealis-components")).status_code
        == 404
    )


# ------------------------------------------------------------------ telemetry


def test_telemetry_series_raw_and_rollup(
    client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]
) -> None:
    h = auth("maintenance_technician")
    params = {"sensor_type": "TEMPERATURE", "from": START.isoformat(), "to": (START + timedelta(minutes=4)).isoformat()}
    raw = client.get(f"{API}/machines/{world['target']}/telemetry", headers=h, params={**params, "bin_seconds": 10})
    assert raw.status_code == 200, raw.text
    body = raw.json()
    assert body["bin_seconds"] == 10 and len(body["points"]) == 24
    assert all(p["n"] == 10 for p in body["points"])
    minute = client.get(f"{API}/machines/{world['target']}/telemetry", headers=h, params={**params, "bin_seconds": 60})
    pts = minute.json()["points"]
    assert len(pts) == 4 and all(p["n"] == 60 for p in pts)
    assert abs(pts[0]["avg"] - sum(p["avg"] for p in body["points"][:6]) / 6) < 1e-6
    auto = client.get(f"{API}/machines/{world['target']}/telemetry", headers=h, params=params).json()
    assert auto["bin_seconds"] == 1 and len(auto["points"]) == 240


def test_executives_only_get_aggregates(
    client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]
) -> None:
    h = auth("executive")
    url = f"{API}/machines/{world['target']}/telemetry"
    params = {"sensor_type": "POWER", "from": START.isoformat(), "to": (START + timedelta(minutes=4)).isoformat()}
    assert client.get(url, headers=h, params={**params, "bin_seconds": 10}).status_code == 403
    ok = client.get(url, headers=h, params={**params, "bin_seconds": 60})
    assert ok.status_code == 200 and len(ok.json()["points"]) == 4
    assert client.get(url, headers=h, params=params).json()["bin_seconds"] == 60  # auto bin is raised, not denied


def test_telemetry_validation(client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]) -> None:
    h = auth("org_admin")
    url = f"{API}/machines/{world['target']}/telemetry"
    base = {"sensor_type": "TEMPERATURE"}
    t0 = START.isoformat()
    assert client.get(url, headers=h, params={**base, "from": t0, "to": t0}).status_code == 422
    too_long = (START + timedelta(days=40)).isoformat()
    assert client.get(url, headers=h, params={**base, "from": t0, "to": too_long}).status_code == 422
    week = (START + timedelta(days=7)).isoformat()
    assert client.get(url, headers=h, params={**base, "from": t0, "to": week, "bin_seconds": 1}).status_code == 422
    assert client.get(url, headers=h, params={"sensor_type": "HUMIDITY"}).status_code == 422


# ------------------------------------------------------------------ anomalies


def test_anomalies_list_filter_and_scope(
    client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]
) -> None:
    org = client.get(f"{API}/anomalies", headers=auth("org_admin")).json()["items"]
    assert len(org) == 3 and {a["anomaly_type"] for a in org} == {"FAULT"}
    assert [a["window_start"] for a in org] == sorted((a["window_start"] for a in org), reverse=True)
    tech = client.get(f"{API}/anomalies", headers=auth("maintenance_technician")).json()["items"]
    assert [a["machine_id"] for a in tech] == [str(world["target"])]
    pm2 = client.get(f"{API}/anomalies", headers=auth("plant_manager", nth=1)).json()["items"]
    assert [a["machine_id"] for a in pm2] == [str(world["other_factory_machine"])]
    critical = client.get(f"{API}/anomalies", headers=auth("org_admin"), params={"min_severity": "CRITICAL"}).json()
    assert len(critical["items"]) == 3
    page = client.get(f"{API}/anomalies", headers=auth("org_admin"), params={"limit": 2}).json()
    rest = client.get(f"{API}/anomalies", headers=auth("org_admin"), params={"cursor": page["next_cursor"]}).json()
    assert len(page["items"]) == 2 and len(rest["items"]) == 1
    assert client.get(f"{API}/anomalies", headers=auth("org_admin", org="borealis-components")).json()["items"] == []


def test_acknowledge_anomaly(
    client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any], owner_conn: psycopg.Connection[Any]
) -> None:
    anomaly = _anomaly_for(client, auth("maintenance_manager"), world["target"])
    url = f"{API}/anomalies/{anomaly['id']}/acknowledge"
    # Visible to the technician but read-only -> 403; another tenant -> 404.
    assert client.post(url, headers=auth("maintenance_technician")).status_code == 403
    assert client.post(url, headers=auth("org_admin", org="borealis-components")).status_code == 404
    r = client.post(url, headers=auth("maintenance_manager"))
    assert r.status_code == 200 and r.json()["status"] == "ACKNOWLEDGED"
    again = client.post(url, headers=auth("maintenance_manager"))
    assert again.json()["acknowledged_at"] == r.json()["acknowledged_at"]
    audited = owner_conn.execute(
        "SELECT count(*) FROM audit_events WHERE action = 'anomaly.acknowledge' AND resource_id = %s", (anomaly["id"],)
    ).fetchone()
    assert audited == (1,)


# ------------------------------------------------------------------ incidents


def test_incidents_scope(client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]) -> None:
    org = client.get(f"{API}/incidents", headers=auth("org_admin")).json()["items"]
    assert len(org) == 3 and all(i["severity"] == "CRITICAL" for i in org)
    tech = client.get(f"{API}/incidents", headers=auth("maintenance_technician")).json()["items"]
    assert [i["line_id"] for i in tech] == [world["tech_line"]]
    pm = client.get(f"{API}/incidents", headers=auth("plant_manager")).json()["items"]
    assert len(pm) == 2 and {i["factory_id"] for i in pm} == {str(world["factory0"])}
    detail = client.get(f"{API}/incidents/{tech[0]['id']}", headers=auth("maintenance_technician"))
    assert detail.status_code == 200 and detail.headers["ETag"] == f'"{tech[0]["version"]}"'
    assert [a["machine_id"] for a in detail.json()["anomalies"]] == [str(world["target"])]
    other = next(i for i in org if i["factory_id"] != str(world["factory0"]))
    assert client.get(f"{API}/incidents/{other['id']}", headers=auth("plant_manager")).status_code == 404
    assert (
        client.get(f"{API}/incidents/{other['id']}", headers=auth("org_admin", org="borealis-components")).status_code
        == 404
    )


def test_incident_lifecycle(
    client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any], owner_conn: psycopg.Connection[Any]
) -> None:
    h = auth("maintenance_manager")
    incident = next(
        i for i in client.get(f"{API}/incidents", headers=h).json()["items"] if i["line_id"] == world["tech_line"]
    )
    url = f"{API}/incidents/{incident['id']}"
    v = incident["version"]
    assert client.patch(url, headers=h, json={"status": "INVESTIGATING"}).status_code == 428
    assert (
        client.patch(url, headers={**h, "If-Match": f'"{v + 5}"'}, json={"status": "INVESTIGATING"}).status_code == 412
    )
    tech = {**auth("maintenance_technician"), "If-Match": f'"{v}"'}
    assert client.patch(url, headers=tech, json={"status": "INVESTIGATING"}).status_code == 403
    r = client.patch(url, headers={**h, "If-Match": f'"{v}"'}, json={"status": "INVESTIGATING"})
    assert r.status_code == 200 and r.json()["status"] == "INVESTIGATING" and r.headers["ETag"] == f'"{v + 1}"'
    no_note = client.patch(url, headers={**h, "If-Match": f'"{v + 1}"'}, json={"status": "RESOLVED"})
    assert no_note.status_code == 422
    done = client.patch(
        url, headers={**h, "If-Match": f'"{v + 1}"'}, json={"status": "RESOLVED", "resolution_note": "Drive replaced"}
    )
    assert done.status_code == 200 and done.json()["resolved_at"] is not None
    closed = client.patch(url, headers={**h, "If-Match": f'"{v + 2}"'}, json={"resolution_note": "edit"})
    assert closed.status_code == 409
    assert client.get(f"{API}/incidents", headers=h, params={"open_only": True}).json()["items"] == [
        i for i in client.get(f"{API}/incidents", headers=h).json()["items"] if i["status"] != "RESOLVED"
    ]
    audited = owner_conn.execute(
        "SELECT count(*) FROM audit_events WHERE action = 'incident.update' AND resource_id = %s", (incident["id"],)
    ).fetchone()
    assert audited == (2,)


# ------------------------------------------------------------------ line health


def test_line_health_reports_availability_extremes_and_anomalies(
    client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]
) -> None:
    params = {"from": START.isoformat(), "to": (START + timedelta(minutes=5)).isoformat()}
    r = client.get(f"{API}/lines/{world['tech_line']}/health", headers=auth("maintenance_technician"), params=params)
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["machines"]) == 10
    by_id = {m["machine_id"]: m for m in body["machines"]}
    target = by_id[str(world["target"])]
    healthy = [m for k, m in by_id.items() if k != str(world["target"])]
    assert target["messages"] == 240  # 4 minutes at one message a second
    assert target["state"] == "FAULT" and target["anomalies"] >= 1
    # Failed 60 s in: roughly a quarter of its messages are RUNNING; the rest of the line ran normally.
    assert target["availability"] < 0.5
    assert all(m["availability"] > 0.5 and m["anomalies"] == 0 for m in healthy)
    assert target["max_temperature"] is not None and target["max_vibration"] is not None
    assert body["availability"] == pytest.approx(
        sum(m["availability"] for m in body["machines"]) / len(body["machines"])
    )


def test_line_health_authorization(client: Any, auth: Callable[..., dict[str, str]], world: dict[str, Any]) -> None:
    line = world["tech_line"]
    other_line = next(
        str(m.info.line_id) for m in world["fleet"] if m.info.machine_id == world["same_factory_other_line"]
    )
    # Aggregates only, so executives (telemetry:read restricted to aggregates) may read it.
    assert client.get(f"{API}/lines/{line}/health", headers=auth("executive")).status_code == 200
    # Supply chain: no telemetry:read -> 403. Technician outside their line, or another tenant: 404.
    assert client.get(f"{API}/lines/{line}/health", headers=auth("supply_chain_manager")).status_code == 403
    assert client.get(f"{API}/lines/{other_line}/health", headers=auth("maintenance_technician")).status_code == 404
    assert (
        client.get(f"{API}/lines/{line}/health", headers=auth("org_admin", org="borealis-components")).status_code
        == 404
    )
    bad = client.get(f"{API}/lines/{line}/health", headers=auth("org_admin"), params={"from": "2026-10-01T06:00:00"})
    assert bad.status_code == 422  # timestamps must carry a timezone
