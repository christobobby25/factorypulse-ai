"""Dashboard summary and SHIFT/DAY rollups (M7)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine

from factorypulse.seed.history import seed_history
from tests.agent_support import owner_exec

pytestmark = pytest.mark.db
API = "/api/v1"
Auth = Callable[..., dict[str, str]]
SECTIONS = {
    "production": "production_metric:read",
    "incidents": "incident:read",
    "fleet": "telemetry:read",
    "maintenance": "maintenance_work_order:read",
    "quality": "defect:read",
    "supply": "inventory_item:read",
    "approvals": "approval_request:read",
    "agents": "agent_run:read",
}

CLEAR_HISTORY = (
    "DELETE FROM production_metrics WHERE period_start >= now() - interval '5 days' OR granularity <> 'HOUR'"
)


@pytest.fixture(scope="module")
def history(database: dict[str, str], seeded: dict[str, Any]) -> Iterator[dict[str, int]]:
    """Four days of synthetic hourly history; removed afterwards so later tests see the plain seed. Live HOUR rows
    left by earlier tests (the business simulator's rollup) are cleared first, so every period starts whole."""
    owner_exec(database, CLEAR_HISTORY)
    engine = create_engine(database["owner"])
    with engine.begin() as conn:
        counts = seed_history(conn, days=4, seed=42)
    engine.dispose()
    yield counts
    owner_exec(database, CLEAR_HISTORY)


def _summary(client: Any, h: dict[str, str], **params: Any) -> dict[str, Any]:
    r = client.get(f"{API}/dashboards/summary", headers=h, params=params)
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def test_day_and_shift_rows_add_up_to_their_hours(history: dict[str, int], database: dict[str, str]) -> None:
    assert history["hour_rows"] > 0 and history["period_rows"] > 0
    # Every DAY and SHIFT row equals the sum of its hours (night shifts start at 22:00 the day before, so
    # shifts are checked against their own hours rather than nested in days).
    for granularity, span in (("DAY", "1 day"), ("SHIFT", "8 hours")):
        rows = owner_exec(
            database,
            f"""SELECT p.units_produced, p.units_scrapped,
                      (SELECT sum(h.units_produced) FROM production_metrics h
                       WHERE h.line_id = p.line_id AND h.granularity = 'HOUR'
                         AND h.period_start >= p.period_start AND h.period_start < p.period_start + interval '{span}'),
                      (SELECT sum(h.units_scrapped) FROM production_metrics h
                       WHERE h.line_id = p.line_id AND h.granularity = 'HOUR'
                         AND h.period_start >= p.period_start AND h.period_start < p.period_start + interval '{span}')
               FROM production_metrics p WHERE p.granularity = '{granularity}'""",
        )
        assert rows, granularity
        for produced, scrapped, hour_produced, hour_scrapped in rows:
            assert (produced, scrapped) == (hour_produced, hour_scrapped), granularity
    # Days start at local midnight: Chicago is UTC-6 in December, Helsinki UTC+2.
    starts = owner_exec(
        database,
        """SELECT DISTINCT f.timezone, EXTRACT(HOUR FROM pm.period_start AT TIME ZONE f.timezone)
           FROM production_metrics pm JOIN production_lines pl ON pl.id = pm.line_id
           JOIN departments dp ON dp.id = pl.department_id JOIN factories f ON f.id = dp.factory_id
           WHERE pm.granularity = 'DAY'""",
    )
    assert {float(h) for _, h in starts} == {0.0}
    shift_hours = owner_exec(
        database,
        """SELECT DISTINCT EXTRACT(HOUR FROM pm.period_start AT TIME ZONE f.timezone)
           FROM production_metrics pm JOIN production_lines pl ON pl.id = pm.line_id
           JOIN departments dp ON dp.id = pl.department_id JOIN factories f ON f.id = dp.factory_id
           WHERE pm.granularity = 'SHIFT'""",
    )
    assert {float(h[0]) for h in shift_hours} <= {6.0, 14.0, 22.0}


def test_metrics_api_serves_each_granularity(history: dict[str, int], client: Any, auth: Auth) -> None:
    h = auth("org_admin")
    for g in ("HOUR", "SHIFT", "DAY"):
        r = client.get(
            f"{API}/production-metrics", headers=h, params={"granularity": g, "from": "2020-01-01T00:00:00Z"}
        )
        assert r.status_code == 422  # the range cap still applies
        since = (datetime.now(UTC) - timedelta(days=4)).isoformat()
        rows = client.get(f"{API}/production-metrics", headers=h, params={"granularity": g, "from": since}).json()
        assert rows and {row["granularity"] for row in rows} == {g}


def test_organization_summary(history: dict[str, int], client: Any, auth: Auth) -> None:
    s = _summary(client, auth("org_admin"), days=3)
    assert all(s[k] is not None for k in SECTIONS)
    prod = s["production"]
    assert prod["totals"]["units_produced"] > 0 and 0.5 < prod["totals"]["oee"] < 0.95
    assert len(prod["breakdown"]) >= 2  # per factory
    assert 3 <= len(prod["trend"]) <= 5  # per local day
    assert sum(b["units_produced"] for b in prod["breakdown"]) == prod["totals"]["units_produced"]
    assert s["fleet"]["machines"] >= 20
    assert s["supply"]["suppliers_by_status"]


def test_totals_match_the_metrics_summary(history: dict[str, int], client: Any, auth: Auth) -> None:
    h = auth("plant_manager")
    s = _summary(client, h, days=3)
    reference = client.get(
        f"{API}/production-metrics/summary",
        headers=h,
        params={"group_by": "factory", "from": s["start"], "to": s["end"]},
    ).json()
    assert len(reference) == 1  # a factory-scoped user's "organization" is their factory
    ref, tot = reference[0], s["production"]["totals"]
    assert tot["units_produced"] == ref["units_produced"] and tot["units_target"] == ref["units_target"]
    for k in ("availability", "performance", "quality", "oee"):
        assert tot[k] == pytest.approx(ref[k], abs=1e-3)


def test_factory_view_and_scope(history: dict[str, int], client: Any, auth: Auth) -> None:
    admin = auth("org_admin")
    org = _summary(client, admin, days=3)
    factories = org["production"]["breakdown"]
    mine = _summary(client, auth("plant_manager"), days=3)
    own = next(f for f in factories if f["units_produced"] == mine["production"]["totals"]["units_produced"])
    view = _summary(client, admin, factory_id=own["key"], days=3)
    assert view["factory_id"] == own["key"]
    assert view["production"]["totals"]["units_produced"] == own["units_produced"]
    assert len(view["production"]["breakdown"]) >= 2  # per line now
    other = next(f["key"] for f in factories if f["key"] != own["key"])
    assert (
        client.get(f"{API}/dashboards/summary", headers=auth("plant_manager"), params={"factory_id": other}).status_code
        == 404
    )
    foreign = client.get(
        f"{API}/factories", headers=auth("org_admin", org="borealis-components"), params={"limit": 1}
    ).json()["items"][0]["id"]
    assert client.get(f"{API}/dashboards/summary", headers=admin, params={"factory_id": foreign}).status_code == 404


@pytest.mark.parametrize(
    "role", ["executive", "supply_chain_manager", "quality_manager", "maintenance_technician", "auditor"]
)
def test_sections_follow_permissions(history: dict[str, int], client: Any, auth: Auth, role: str) -> None:
    h = auth(role)
    perms = set(client.get(f"{API}/me", headers=h).json()["permissions"])
    s = _summary(client, h)
    for section, permission in SECTIONS.items():
        assert (s[section] is not None) == (permission in perms), (role, section)
