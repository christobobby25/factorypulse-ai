"""Stream processor → persistence → correlator, against the test database (no Event Hubs needed).

Drives the simulator through the real processor, then the same persistence and correlation code the workers
run, and checks the escalation funnel: readings → anomalies → incidents → agent tasks, with idempotency.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.bus.postgres import PgConsumer
from factorypulse.incidents.correlator import QUEUE, handle_anomaly
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.scenarios import Injection, Kind
from factorypulse.stream.persist import load_registry, persist_outputs
from factorypulse.stream.runner import idle_watermark
from factorypulse.timeseries.store import PostgresTimeSeriesStore
from tests.streaming_support import CLEAN_SQL, run, seeded_fleet, simulate

pytestmark = pytest.mark.db
_starts = iter(datetime(2026, 11, 1, tzinfo=UTC) + timedelta(days=i) for i in range(1000))


@pytest.fixture(scope="module")
def fleet(database: dict[str, str], seeded: dict[str, Any]) -> list[MachineSpec]:
    return seeded_fleet(database["owner"])


@pytest.fixture
def clean(owner_conn: psycopg.Connection[Any]) -> psycopg.Connection[Any]:
    for sql in CLEAN_SQL:
        owner_conn.execute(sql)
    owner_conn.commit()
    return owner_conn


def by_line(fleet: list[MachineSpec]) -> dict[uuid.UUID, list[MachineSpec]]:
    out: dict[uuid.UUID, list[MachineSpec]] = {}
    for m in fleet:
        out.setdefault(m.info.line_id, []).append(m)
    return out


def test_registry_matches_the_asset_model(database: dict[str, str], fleet: list[MachineSpec], clean: Any) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            registry = await load_registry(s)
        ids = {m.info.machine_id for m in fleet}
        assert ids <= set(registry)
        sample = registry[fleet[0].info.machine_id]
        assert sample.envelopes["TEMPERATURE"].max_crit > sample.envelopes["TEMPERATURE"].nominal
        assert sample.scope_path.startswith("o_")

    run(database["worker"], body)


def test_fault_becomes_incident_and_agent_task(
    database: dict[str, str], fleet: list[MachineSpec], clean: psycopg.Connection[Any]
) -> None:
    line = next(iter(by_line(fleet).values()))
    a, b = line[0].info.machine_id, line[1].info.machine_id
    other_line_machine = next(ms for lid, ms in by_line(fleet).items() if lid != line[0].info.line_id)[0]
    inj = [
        Injection(Kind.SUDDEN_FAILURE, 60, 600, [a]),  # still down when the run ends
        Injection(Kind.SUDDEN_FAILURE, 90, 60, [b]),
        Injection(Kind.SUDDEN_FAILURE, 100, 60, [other_line_machine.info.machine_id]),
    ]

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        _, found = await simulate(sm, fleet, inj, 180, start=next(_starts))
        assert sorted(x.anomaly_type.value for x in found) == ["FAULT"] * 3
        consumer = PgConsumer(sm, QUEUE, handle_anomaly)
        assert await consumer.drain() == 3
        assert consumer.stats.dead_lettered == 0

    run(database["worker"], body)
    incidents = clean.execute(
        "SELECT correlation_key, severity, anomaly_count, cardinality(machine_ids), title "
        "FROM incidents ORDER BY anomaly_count DESC"
    ).fetchall()
    assert [(i[1], i[2], i[3]) for i in incidents] == [("CRITICAL", 2, 2), ("CRITICAL", 1, 1)]
    assert incidents[0][0] == f"line:{line[0].info.line_id}"
    assert incidents[0][4].startswith("Machine fault on ")
    assert clean.execute("SELECT count(*) FROM machine_anomalies WHERE incident_id IS NULL").fetchone() == (0,)
    # One agent task per CRITICAL incident (the second fault on the line is inside the cooldown).
    assert clean.execute("SELECT count(*) FROM bus_messages WHERE queue = 'agent-tasks'").fetchone() == (2,)
    assert clean.execute("SELECT count(*) FROM audit_events WHERE action LIKE 'incident.%'").fetchone()[0] >= 3
    state = clean.execute("SELECT state, active_anomalies FROM machine_state WHERE machine_id = %s", (a,)).fetchone()
    assert state == ("FAULT", 1)


def test_factory_outage_is_one_incident(
    database: dict[str, str], fleet: list[MachineSpec], clean: psycopg.Connection[Any]
) -> None:
    factory = fleet[0].info.factory_id
    in_factory = [m.info.machine_id for m in fleet if m.info.factory_id == factory]
    lines = {m.info.line_id for m in fleet if m.info.factory_id == factory}
    assert len(lines) > 1

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        _, found = await simulate(
            sm, fleet, [Injection(Kind.FACTORY_DOWNTIME, 60, 120, in_factory)], 150, start=next(_starts)
        )
        offline = [x for x in found if x.anomaly_type.value == "OFFLINE"]
        running = {x.machine.machine_id for x in offline}
        assert offline and running <= set(in_factory)
        await PgConsumer(sm, QUEUE, handle_anomaly).drain()

    run(database["worker"], body)
    rows = clean.execute("SELECT correlation_key, line_id, title FROM incidents").fetchall()
    assert len(rows) == 1
    assert rows[0][0] == f"factory:{factory}:offline" and rows[0][1] is None
    assert rows[0][2].startswith("Machines offline at ")


def test_replay_and_redelivery_are_idempotent(
    database: dict[str, str], fleet: list[MachineSpec], clean: psycopg.Connection[Any]
) -> None:
    target = fleet[3].info.machine_id
    inj = [Injection(Kind.SUDDEN_FAILURE, 30, 60, [target])]

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        _, found = await simulate(sm, fleet, inj, 90, start=next(_starts))
        assert len(found) == 1
        # The stream worker crashes before checkpointing and re-persists the same output.
        async with sm() as s, s.begin():
            assert await persist_outputs(s, found, []) == 0
        consumer = PgConsumer(sm, QUEUE, handle_anomaly)
        assert await consumer.drain() == 1
        # The bus redelivers the anomaly event (e.g. lock lost after commit).
        clean.execute("UPDATE bus_messages SET status = 'PENDING' WHERE queue = 'correlator'")
        clean.commit()
        assert await consumer.drain() == 1
        assert consumer.stats.dead_lettered == 0

    run(database["worker"], body)
    assert clean.execute("SELECT count(*) FROM machine_anomalies").fetchone() == (1,)
    assert clean.execute("SELECT count(*), max(anomaly_count) FROM incidents").fetchone() == (1, 1)
    assert clean.execute("SELECT count(*) FROM bus_messages WHERE queue = 'agent-tasks'").fetchone() == (1,)


def test_time_series_writes_are_idempotent(
    database: dict[str, str], fleet: list[MachineSpec], clean: psycopg.Connection[Any]
) -> None:
    start = next(_starts)
    ticks = list(Simulator(fleet[:2], seed=1, start=start).ticks(120))
    store = PostgresTimeSeriesStore()
    machine = fleet[0].info.machine_id

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        for _ in range(2):  # the second pass is a replay
            async with sm() as s, s.begin():
                for t in ticks:
                    await store.write(s, t.messages)
        async with sm() as s, s.begin():
            await s.execute(text("SELECT set_config('app.org_id', :o, true)"), {"o": str(fleet[0].info.org_id)})
            org = fleet[0].info.org_id
            raw = await store.series(s, org, machine, "TEMPERATURE", start, start + timedelta(minutes=2), 10)
            minute = await store.series(s, org, machine, "TEMPERATURE", start, start + timedelta(minutes=2), 60)
            health = await store.line_health(s, org, fleet[0].info.line_id, start, start + timedelta(minutes=2))
        assert len(raw) == 12
        assert len(minute) == 2
        assert minute[0].n == 60
        # Line health from the same rollup: the replay counted nothing twice, availability is exact.
        mine = next(h for h in health if h.machine_id == machine)
        msgs = [m for t in ticks for m in t.messages if m.machine_id == machine]
        assert mine.messages == len(msgs) == 120
        expected = sum(1 for m in msgs if m.state == "RUNNING") / len(msgs)
        assert mine.availability == pytest.approx(expected)
        temps = [r.value for m in msgs for r in m.readings if r.type == "TEMPERATURE" and r.quality.value != "BAD"]
        assert mine.max_temperature == pytest.approx(max(temps))
        assert abs(minute[0].avg - sum(p.avg * p.n for p in raw[:6]) / 60) < 1e-6
        assert minute[0].max == max(p.max for p in raw[:6])

    run(database["worker"], body)
    n = clean.execute(
        "SELECT count(*) FROM ts_readings WHERE machine_id = %s AND sensor_type = 'TEMPERATURE'", (machine,)
    ).fetchone()
    assert n == (120,)
    # Ingest counters (M10) count stored readings only, so the replay added nothing.
    org, end = fleet[0].info.org_id, start + timedelta(minutes=2)
    stored = clean.execute(
        "SELECT count(*) FROM ts_readings WHERE organization_id = %s AND ts >= %s AND ts < %s", (org, start, end)
    ).fetchone()
    counted = clean.execute(
        "SELECT sum(readings) FROM ts_ingest_minute WHERE organization_id = %s AND minute >= %s AND minute < %s",
        (org, start, end),
    ).fetchone()
    assert stored is not None and counted is not None and counted[0] == stored[0] > 0


def test_idle_watermark_only_follows_the_wall_clock_when_live() -> None:
    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    seen = time.monotonic() - 45
    assert idle_watermark((now - timedelta(seconds=50), seen), had_events=True, now=now) == now - timedelta(seconds=50)
    live = idle_watermark((now - timedelta(seconds=50), seen), had_events=False, now=now)
    assert now - timedelta(seconds=6) <= live <= now
    replay = now + timedelta(hours=3)
    assert idle_watermark((replay, seen), had_events=False, now=now) == replay


def test_stale_partitions_detects_a_reset_hub() -> None:
    from factorypulse.stream.runner import stale_partitions

    # Partition 0 was reset (checkpoint far ahead of the newest event); 1 is normal; 2 has no events yet.
    assert stale_partitions({"0": 79_095, "1": 3_000, "2": 10}, {"0": 2_899, "1": 3_019, "2": -1}) == {"0", "2"}
    assert stale_partitions({"0": 5}, {"0": 5}) == set()
    assert stale_partitions({}, {"0": 5}) == set()
