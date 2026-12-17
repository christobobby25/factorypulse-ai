"""History backfill (M10): bulk-loaded history is the live simulator's data, with consistent minute rollups."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest

from factorypulse.events.models import MachineRunState, ReadingQuality
from factorypulse.simulator import backfill
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import synthetic_fleet

END = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)  # far from any other test's data


@pytest.fixture
def dsn(database: dict[str, Any]) -> Any:
    dsn = backfill.libpq_dsn(database["owner"])
    yield dsn
    with psycopg.connect(dsn) as conn:
        conn.execute("DELETE FROM ts_readings WHERE ts >= '2026-01-05' AND ts < '2026-01-06'")
        conn.execute("DELETE FROM ts_minute WHERE minute >= '2026-01-05' AND minute < '2026-01-06'")
        conn.execute("DELETE FROM ts_ingest_minute WHERE minute >= '2026-01-05' AND minute < '2026-01-06'")


def test_plan_aligns_the_window() -> None:
    p = backfill.plan(1.5, 30, 1, datetime(2026, 1, 5, 12, 0, 40, tzinfo=UTC))
    assert (p.start, p.end, p.ticks) == (
        datetime(2026, 1, 5, 10, 30, tzinfo=UTC),
        datetime(2026, 1, 5, 12, tzinfo=UTC),
        180,
    )
    with pytest.raises(ValueError, match="interval"):
        backfill.plan(1, 45, 1)


def test_backfill_matches_the_live_engine_and_rolls_up(dsn: str) -> None:
    fleet = synthetic_fleet(lines=2, machines_per_line=3)
    p = backfill.plan(0.25, 30, 11, END)  # 15 minutes, 30 ticks
    assert not backfill.window_has_data(dsn, fleet, p)

    result = backfill.run_backfill(dsn, fleet, p, workers=4)  # the split must not change the data

    expected: dict[tuple[str, str, int], float] = {}
    minutes: dict[tuple[str, str, datetime], list[float]] = defaultdict(list)
    running: dict[tuple[str, str, datetime], int] = defaultdict(int)
    for tick in Simulator(fleet, seed=11, start=p.start, interval_s=30).ticks(p.ticks * 30):
        for m in tick.messages:
            for r in m.readings:
                if r.quality is ReadingQuality.BAD:
                    continue
                expected[(str(m.machine_id), r.type, m.seq)] = r.value
                key = (str(m.machine_id), r.type, m.ts.replace(second=0))
                minutes[key].append(r.value)
                running[key] += m.state is MachineRunState.RUNNING

    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT machine_id::text, sensor_type, seq, value FROM ts_readings WHERE ts >= %s AND ts < %s",
            (p.start, p.end),
        ).fetchall()
        rollup = conn.execute(
            "SELECT machine_id::text, sensor_type, minute, n, sum_value, min_value, max_value, running_n "
            "FROM ts_minute WHERE minute >= %s AND minute < %s",
            (p.start, p.end),
        ).fetchall()

    assert result.readings == len(rows) == len(expected)
    assert {(m, s, q): v for m, s, q, v in rows} == expected
    assert result.minute_rows == len(rollup) == len(minutes)
    for machine, sensor, minute, n, total, lo, hi, run in rollup:
        values = minutes[(machine, sensor, minute)]
        assert (n, lo, hi, run) == (len(values), min(values), max(values), running[(machine, sensor, minute)])
        assert total == pytest.approx(sum(values))

    with psycopg.connect(dsn) as conn:
        counted = conn.execute(
            "SELECT sum(readings) FROM ts_ingest_minute WHERE minute >= %s AND minute < %s", (p.start, p.end)
        ).fetchone()
    assert counted is not None and counted[0] == len(expected)  # ingest counters (System Monitoring)
    assert backfill.window_has_data(dsn, fleet, p)  # a second run would refuse
