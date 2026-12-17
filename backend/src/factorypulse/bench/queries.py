"""Time-series query benchmark (M10): the store's real queries, as the API runs them (app role, RLS on).

Each case picks a random machine or line per iteration (fixed seed), so the numbers include index lookups across
the whole table rather than one hot series. The window ends at the newest reading in the store.
"""

from __future__ import annotations

import math
import random
import statistics
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from factorypulse.core.db import set_tenant_context
from factorypulse.timeseries.store import PostgresTimeSeriesStore


@dataclass
class CaseResult:
    name: str
    description: str
    iterations: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_rows: float


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile: the smallest value with at least ``q`` % of the values at or below it."""
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(q / 100 * len(ordered)) - 1))
    return ordered[k]


async def run(
    app_url: str, owner_url: str, iterations: int = 200, seed: int = 1, end_at: datetime | None = None
) -> dict[str, Any]:
    """``end_at`` ends every window (default: the newest reading). Pin it to the backfill's end once live runs
    have added a few minutes for part of the fleet, so every series has data."""
    owner = create_async_engine(owner_url)
    async with owner.connect() as conn:
        machines = (await conn.execute(text("SELECT id, organization_id, line_id FROM machines"))).all()
        lines = sorted({(m.line_id, m.organization_id) for m in machines})
        newest: datetime = (await conn.execute(text("SELECT max(ts) FROM ts_readings"))).scalar_one()
        oldest: datetime = (await conn.execute(text("SELECT min(ts) FROM ts_readings"))).scalar_one()
        counts = (
            await conn.execute(
                text(
                    "SELECT (SELECT reltuples::bigint FROM pg_class WHERE relname = 'ts_readings'),"
                    " (SELECT reltuples::bigint FROM pg_class WHERE relname = 'ts_minute')"
                )
            )
        ).one()
    await owner.dispose()
    if newest is None:
        raise SystemExit("ts_readings is empty: run fp-sim backfill first")

    engine = create_async_engine(app_url, pool_size=2)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    store = PostgresTimeSeriesStore()
    rng = random.Random(seed)  # noqa: S311  # benchmark sampling, not security
    end = end_at if end_at is not None else newest + timedelta(seconds=1)
    span = end - oldest

    async def series(
        window: timedelta, bin_s: int, sensor: str = "TEMPERATURE"
    ) -> Callable[[AsyncSession], Awaitable[int]]:
        m = rng.choice(machines)

        async def q(s: AsyncSession) -> int:
            await set_tenant_context(s, org_id=m.organization_id)
            return len(await store.series(s, m.organization_id, m.id, sensor, end - window, end, bin_s))

        return q

    async def health(window: timedelta) -> Callable[[AsyncSession], Awaitable[int]]:
        line, org = rng.choice(lines)

        async def q(s: AsyncSession) -> int:
            await set_tenant_context(s, org_id=org)
            return len(await store.line_health(s, org, line, end - window, end))

        return q

    async def org_rate(window: timedelta) -> Callable[[AsyncSession], Awaitable[int]]:
        """Organization-wide readings per minute (the System Monitoring ingest chart's query shape)."""
        org = rng.choice(machines).organization_id

        async def q(s: AsyncSession) -> int:
            await set_tenant_context(s, org_id=org)
            rows = await s.execute(
                text(
                    "SELECT minute, sum(n) FROM ts_minute WHERE minute >= :start AND minute < :end "
                    "GROUP BY minute ORDER BY minute"
                ),
                {"start": end - window, "end": end},
            )
            return len(rows.all())

        return q

    async def org_ingest(window: timedelta) -> Callable[[AsyncSession], Awaitable[int]]:
        org = rng.choice(machines).organization_id

        async def q(s: AsyncSession) -> int:
            await set_tenant_context(s, org_id=org)
            rows = await s.execute(
                text(
                    "SELECT date_trunc('hour', minute), sum(readings) FROM ts_ingest_minute "
                    "WHERE minute >= :start AND minute < :end GROUP BY 1 ORDER BY 1"
                ),
                {"start": end - window, "end": end},
            )
            return len(rows.all())

        return q

    cases: list[tuple[str, str, Callable[[], Awaitable[Callable[[AsyncSession], Awaitable[int]]]]]] = [
        (
            "series_raw_1h_10s",
            "one sensor, last hour, 10 s bins (raw readings)",
            lambda: series(timedelta(hours=1), 10),
        ),
        ("series_raw_6h_30s", "one sensor, last 6 h, 30 s bins (raw readings)", lambda: series(timedelta(hours=6), 30)),
        (
            "series_rollup_24h_5m",
            "one sensor, last 24 h, 5 min bins (minute rollup)",
            lambda: series(timedelta(hours=24), 300),
        ),
        ("series_rollup_all_1h", "one sensor, whole history, 1 h bins (minute rollup)", lambda: series(span, 3600)),
        ("line_health_1h", "one line (10 machines), last hour", lambda: health(timedelta(hours=1))),
        ("line_health_24h", "one line (10 machines), last 24 h", lambda: health(timedelta(hours=24))),
        (
            "org_rate_1h",
            "whole organization, readings per minute from the minute rollup, last hour (the M9 System "
            "Monitoring query)",
            lambda: org_rate(timedelta(hours=1)),
        ),
        (
            "org_ingest_24h",
            "whole organization, readings per hour from the ingest counters, last 24 h (M10)",
            lambda: org_ingest(timedelta(hours=24)),
        ),
    ]
    results: list[CaseResult] = []
    for name, description, make in cases:
        durations: list[float] = []
        rows: list[int] = []
        for i in range(iterations + 5):
            q = await make()
            async with sessions() as s, s.begin():
                started = time.perf_counter()
                n = await q(s)
                elapsed = (time.perf_counter() - started) * 1000
            if i >= 5:  # warm-up: connections and plans
                durations.append(elapsed)
                rows.append(n)
        results.append(
            CaseResult(
                name=name,
                description=description,
                iterations=iterations,
                p50_ms=round(percentile(durations, 50), 2),
                p95_ms=round(percentile(durations, 95), 2),
                p99_ms=round(percentile(durations, 99), 2),
                max_ms=round(max(durations), 2),
                mean_rows=round(statistics.fmean(rows), 1),
            )
        )
    await engine.dispose()
    return {
        "ts_readings_rows": int(counts[0]),
        "ts_minute_rows": int(counts[1]),
        "machines": len(machines),
        "lines": len(lines),
        "window": {"start": oldest.isoformat(), "end": end.isoformat(), "newest_reading": newest.isoformat()},
        "iterations": iterations,
        "cases": [r.__dict__ for r in results],
    }
