"""Time-series storage behind one interface (ADR-0007).

* ``PostgresTimeSeriesStore``: zero-cost local tier. Raw readings in ``ts_readings`` (PK on machine, sensor
  and seq = duplicate protection), per-minute rollups in ``ts_minute``. Tenant isolation is RLS.
* ``AdxTimeSeriesStore`` (timeseries/adx.py): Azure Data Explorer (doc 02 §8), tier C. ADX has no RLS, so every
  query names the organization explicitly.

Writes are idempotent: only readings that were actually inserted (not duplicates) feed the minute rollups.
"""

from __future__ import annotations

import secrets
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.core.config import Settings
from factorypulse.core.db import set_tenant_context
from factorypulse.events.models import MachineTelemetry, ReadingQuality

MAX_POINTS = 10_000


@dataclass(frozen=True)
class SeriesPoint:
    ts: datetime
    avg: float
    min: float
    max: float
    n: int


@dataclass(frozen=True)
class MachineHealth:
    """One machine's health over a period: messages seen, share of them RUNNING, and sensor extremes."""

    machine_id: uuid.UUID
    messages: int
    availability: float | None
    max_temperature: float | None
    max_vibration: float | None


class TimeSeriesStore(Protocol):
    async def write(self, session: AsyncSession, messages: list[MachineTelemetry]) -> int: ...

    async def series(
        self,
        session: AsyncSession,
        org_id: uuid.UUID,
        machine_id: uuid.UUID,
        sensor_type: str,
        start: datetime,
        end: datetime,
        bin_seconds: int,
    ) -> list[SeriesPoint]: ...

    async def line_health(
        self, session: AsyncSession, org_id: uuid.UUID, line_id: uuid.UUID, start: datetime, end: datetime
    ) -> list[MachineHealth]: ...


def build_store(settings: Settings) -> TimeSeriesStore:
    if settings.timeseries_backend == "adx":
        from factorypulse.timeseries.adx import AdxTimeSeriesStore

        return AdxTimeSeriesStore.from_settings(settings)
    return PostgresTimeSeriesStore()


INGEST_SHARDS = 16  # ts_ingest_minute.shard (migration 0010)


class PostgresTimeSeriesStore:
    async def write(self, session: AsyncSession, messages: list[MachineTelemetry]) -> int:
        """Insert readings (all organizations in ``messages``); returns the number of new readings."""
        by_org: dict[uuid.UUID, list[MachineTelemetry]] = defaultdict(list)
        for m in messages:
            by_org[m.org_id].append(m)
        inserted_total = 0
        shard = secrets.randbelow(INGEST_SHARDS)  # spreads concurrent batches over the counter rows
        for org_id, msgs in sorted(by_org.items()):  # a fixed lock order across concurrent batches
            await set_tenant_context(session, org_id=org_id, actor_type="SYSTEM")
            cols: dict[str, list[object]] = {k: [] for k in ("machine", "sensor", "ts", "seq", "value", "quality")}
            running = {(m.machine_id, m.seq) for m in msgs if m.state == "RUNNING"}
            for m in msgs:
                for r in m.readings:
                    if r.quality is ReadingQuality.BAD:
                        continue
                    cols["machine"].append(m.machine_id)
                    cols["sensor"].append(r.type)
                    cols["ts"].append(m.ts)
                    cols["seq"].append(m.seq)
                    cols["value"].append(r.value)
                    cols["quality"].append(r.quality.value)
            if not cols["machine"]:
                continue
            rows = (
                await session.execute(
                    text("""
                    INSERT INTO ts_readings (organization_id, machine_id, sensor_type, ts, seq, value, quality)
                    SELECT :org, * FROM unnest(CAST(:machine AS uuid[]), CAST(:sensor AS text[]),
                        CAST(:ts AS timestamptz[]), CAST(:seq AS bigint[]), CAST(:value AS float8[]),
                        CAST(:quality AS text[]))
                    ON CONFLICT DO NOTHING
                    RETURNING machine_id, sensor_type, date_trunc('minute', ts), value, seq
                """),
                    {"org": org_id, **cols},
                )
            ).all()
            inserted_total += len(rows)
            if not rows:
                continue
            agg: dict[tuple[uuid.UUID, str, datetime], list[float]] = {}
            for machine, sensor, minute, value, seq in rows:
                run = 1 if (machine, seq) in running else 0
                a = agg.get((machine, sensor, minute))
                if a is None:
                    agg[(machine, sensor, minute)] = [1, value, value, value, run]
                else:
                    a[0] += 1
                    a[1] += value
                    a[2] = min(a[2], value)
                    a[3] = max(a[3], value)
                    a[4] += run
            per_minute: dict[datetime, int] = defaultdict(int)
            for (_machine, _sensor, minute), a in agg.items():
                per_minute[minute] += int(a[0])
            minutes = sorted(per_minute)
            # Ingest counters (M10, migration 0010): System Monitoring reads these, not ts_minute.
            await session.execute(
                text("""
                    INSERT INTO ts_ingest_minute (organization_id, minute, shard, readings)
                    SELECT :org, m, :shard, n
                    FROM unnest(CAST(:minute AS timestamptz[]), CAST(:n AS bigint[])) AS u(m, n)
                    ON CONFLICT (organization_id, minute, shard) DO UPDATE
                        SET readings = ts_ingest_minute.readings + EXCLUDED.readings
                """),
                {"org": org_id, "shard": shard, "minute": minutes, "n": [per_minute[m] for m in minutes]},
            )
            keys = list(agg)
            await session.execute(
                text("""
                    INSERT INTO ts_minute (organization_id, machine_id, sensor_type, minute, n, sum_value,
                                           min_value, max_value, running_n)
                    SELECT :org, * FROM unnest(CAST(:machine AS uuid[]), CAST(:sensor AS text[]),
                        CAST(:minute AS timestamptz[]), CAST(:n AS int[]), CAST(:s AS float8[]),
                        CAST(:mn AS float8[]), CAST(:mx AS float8[]), CAST(:run AS int[]))
                    ON CONFLICT (machine_id, sensor_type, minute) DO UPDATE SET
                        n = ts_minute.n + EXCLUDED.n,
                        running_n = ts_minute.running_n + EXCLUDED.running_n,
                        sum_value = ts_minute.sum_value + EXCLUDED.sum_value,
                        min_value = least(ts_minute.min_value, EXCLUDED.min_value),
                        max_value = greatest(ts_minute.max_value, EXCLUDED.max_value)
                """),
                {
                    "org": org_id,
                    "machine": [k[0] for k in keys],
                    "sensor": [k[1] for k in keys],
                    "minute": [k[2] for k in keys],
                    "n": [int(agg[k][0]) for k in keys],
                    "s": [agg[k][1] for k in keys],
                    "mn": [agg[k][2] for k in keys],
                    "mx": [agg[k][3] for k in keys],
                    "run": [int(agg[k][4]) for k in keys],
                },
            )
        return inserted_total

    async def series(
        self,
        session: AsyncSession,
        org_id: uuid.UUID,
        machine_id: uuid.UUID,
        sensor_type: str,
        start: datetime,
        end: datetime,
        bin_seconds: int,
    ) -> list[SeriesPoint]:
        """Binned series (``org_id`` is enforced by RLS on this tier). Bins of 60 s or more read the minute
        rollup; finer bins read raw readings."""
        if bin_seconds >= 60 and bin_seconds % 60 == 0:
            sql = """
                SELECT date_bin(make_interval(secs => :bin), minute, TIMESTAMPTZ '2000-01-01') AS b,
                       sum(sum_value) / sum(n), min(min_value), max(max_value), sum(n)::int
                FROM ts_minute
                WHERE machine_id = :machine AND sensor_type = :sensor AND minute >= :start AND minute < :end
                GROUP BY b ORDER BY b
            """
        else:
            sql = """
                SELECT date_bin(make_interval(secs => :bin), ts, TIMESTAMPTZ '2000-01-01') AS b,
                       avg(value), min(value), max(value), count(*)::int
                FROM ts_readings
                WHERE machine_id = :machine AND sensor_type = :sensor AND ts >= :start AND ts < :end
                GROUP BY b ORDER BY b
            """
        rows = await session.execute(
            text(sql),
            {"bin": bin_seconds, "machine": machine_id, "sensor": sensor_type, "start": start, "end": end},
        )
        return [SeriesPoint(ts=r[0], avg=float(r[1]), min=float(r[2]), max=float(r[3]), n=r[4]) for r in rows]

    async def line_health(
        self, session: AsyncSession, org_id: uuid.UUID, line_id: uuid.UUID, start: datetime, end: datetime
    ) -> list[MachineHealth]:
        """Per machine on the line, from the minute rollup (whole minutes overlapping the period)."""
        rows = await session.execute(
            text("""
                WITH per_sensor AS (
                    SELECT t.machine_id, t.sensor_type, sum(t.n) AS n, sum(t.running_n) AS running,
                           max(t.max_value) AS mx
                    FROM ts_minute t JOIN machines m ON m.id = t.machine_id
                    WHERE m.line_id = :line AND t.minute >= date_trunc('minute', :start) AND t.minute < :end
                    GROUP BY t.machine_id, t.sensor_type
                )
                SELECT machine_id,
                       max(n)::int AS messages,
                       sum(running)::float8 / nullif(sum(n), 0) AS availability,
                       max(mx) FILTER (WHERE sensor_type = 'TEMPERATURE') AS max_temperature,
                       max(mx) FILTER (WHERE sensor_type = 'VIBRATION') AS max_vibration
                FROM per_sensor GROUP BY machine_id
                ORDER BY availability ASC NULLS FIRST, machine_id
            """),
            {"line": line_id, "start": start, "end": end},
        )
        return [
            MachineHealth(
                machine_id=r.machine_id,
                messages=r.messages,
                availability=r.availability,
                max_temperature=r.max_temperature,
                max_vibration=r.max_vibration,
            )
            for r in rows
        ]
