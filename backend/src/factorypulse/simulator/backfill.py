"""History backfill (M10): generate days of telemetry for a whole fleet and bulk-load it into the local time-series
store (``ts_readings`` and the ``ts_minute`` rollup).

* **Same physics as the live simulator.** Every machine runs ``MachineSim`` with the random stream the live engine
  derives from ``(seed, machine id)``, and ``seq`` is the same tick index (epoch ms // interval ms). A backfilled
  period therefore collides with a live replay of it (primary key), never duplicates it.
* **Parallel and deterministic.** Machines are split across worker processes. Each machine's series depends only
  on its own stream, so the split never changes the data.
* **Bulk load, not the ingestion path.** Rows go straight in with ``COPY`` on the owner connection (the seed
  role), and each worker writes complete minute rollups for its own machines. The ingestion path (Event Hubs →
  stream-processor → ts-sink) is measured separately (``fp-bench ingest``). BAD-quality readings are skipped, as
  the ts-sink does.
* **Refuses to overwrite.** If the target window already holds readings for these machines it stops; delete them
  first (or pick another window).

Azure tier: the same generator would write Parquet for ADX ingestion; that path needs Kustainer (x86) and is not
built (doc 08).
"""

from __future__ import annotations

import io
import math
import os
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
import psycopg

from factorypulse.events.models import MachineRunState, ReadingQuality
from factorypulse.simulator.engine import _words
from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.physics import MachineSim, Perturbation

FLUSH_ROWS = 250_000  # readings per COPY transaction and worker


@dataclass(frozen=True)
class BackfillPlan:
    start: datetime
    end: datetime
    interval_s: int
    seed: int

    @property
    def ticks(self) -> int:
        return int((self.end - self.start).total_seconds()) // self.interval_s


@dataclass
class BackfillResult:
    machines: int = 0
    readings: int = 0
    minute_rows: int = 0
    seconds: float = 0.0
    workers: int = 0

    @property
    def readings_per_second(self) -> float:
        return self.readings / self.seconds if self.seconds else 0.0


def plan(hours: float, interval_s: int, seed: int, end: datetime | None = None) -> BackfillPlan:
    """A window of ``hours`` ending at ``end`` (default: now), aligned to whole minutes and to the interval."""
    if interval_s <= 0 or (60 % interval_s and interval_s % 60):
        raise ValueError("interval must divide a minute, or be a whole number of minutes")
    end = (end or datetime.now(UTC)).astimezone(UTC).replace(second=0, microsecond=0)
    start = end - timedelta(seconds=round(hours * 3600))
    step = max(interval_s, 60)
    start = datetime.fromtimestamp(math.ceil(start.timestamp() / step) * step, UTC)
    return BackfillPlan(start=start, end=end, interval_s=interval_s, seed=seed)


def libpq_dsn(sqlalchemy_url: str) -> str:
    return sqlalchemy_url.replace("postgresql+psycopg://", "postgresql://", 1)


def window_has_data(dsn: str, fleet: Sequence[MachineSpec], p: BackfillPlan) -> bool:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT 1 FROM ts_readings WHERE ts >= %s AND ts < %s AND machine_id = ANY(%s) LIMIT 1",
            (p.start, p.end, [s.info.machine_id for s in fleet]),
        ).fetchone()
    return row is not None


def run_backfill(dsn: str, fleet: Sequence[MachineSpec], p: BackfillPlan, workers: int | None = None) -> BackfillResult:
    workers = max(1, min(workers or (os.cpu_count() or 2) - 2, len(fleet)))
    chunks = [list(fleet[i::workers]) for i in range(workers)]
    started = time.perf_counter()
    result = BackfillResult(machines=len(fleet), workers=workers)
    ingest: dict[tuple[str, str], int] = {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_generate, dsn, chunk, p) for chunk in chunks if chunk]
        for f in as_completed(futures):
            readings, minutes, counts = f.result()
            result.readings += readings
            result.minute_rows += minutes
            for key, n in counts.items():
                ingest[key] = ingest.get(key, 0) + n
    with psycopg.connect(dsn, autocommit=True) as conn:
        if ingest:  # ingest counters (migration 0010), added to whatever the window already counts
            keys = sorted(ingest)
            conn.execute(
                """INSERT INTO ts_ingest_minute (organization_id, minute, shard, readings)
                   SELECT o, m, 0, n FROM unnest(%s::uuid[], %s::timestamptz[], %s::bigint[]) AS u(o, m, n)
                   ON CONFLICT (organization_id, minute, shard) DO UPDATE
                       SET readings = ts_ingest_minute.readings + EXCLUDED.readings""",
                ([k[0] for k in keys], [k[1] for k in keys], [ingest[k] for k in keys]),
            )
        conn.execute("ANALYZE ts_readings")
        conn.execute("ANALYZE ts_minute")
    result.seconds = time.perf_counter() - started
    return result


def _generate(dsn: str, specs: list[MachineSpec], p: BackfillPlan) -> tuple[int, int, dict[tuple[str, str], int]]:
    """One worker: step its machines tick by tick and COPY readings and complete minute rollups."""
    start_ts = p.start.timestamp()
    sims = [
        MachineSim(s, np.random.default_rng(np.random.SeedSequence([p.seed, *_words(s.info.machine_id)])), start_ts)
        for s in specs
    ]
    ids = [(str(s.info.org_id), str(s.info.machine_id)) for s in specs]
    interval_ms = p.interval_s * 1000
    healthy = Perturbation()
    readings_buf, minute_buf = io.StringIO(), io.StringIO()
    pending = written = minute_rows = 0
    # (machine index, sensor) -> [n, sum, min, max, running_n] for the current minute
    agg: dict[tuple[int, str], list[float]] = {}
    current_minute: str | None = None
    counts: dict[tuple[str, str], int] = {}  # (organization, minute) -> readings

    def flush_minute(minute: str) -> None:
        nonlocal minute_rows
        for (i, sensor), a in agg.items():
            org, machine = ids[i]
            counts[(org, minute)] = counts.get((org, minute), 0) + int(a[0])
            minute_buf.write(
                f"{org}\t{machine}\t{sensor}\t{minute}\t{int(a[0])}\t{a[1]!r}\t{a[2]!r}\t{a[3]!r}\t{int(a[4])}\n"
            )
        minute_rows += len(agg)
        agg.clear()

    with psycopg.connect(dsn) as conn:

        def copy_out() -> None:
            nonlocal pending, written
            with conn.cursor() as cur:
                with cur.copy(
                    "COPY ts_readings (organization_id, machine_id, sensor_type, ts, seq, value, quality) FROM STDIN"
                ) as copy:
                    copy.write(readings_buf.getvalue())
                if minute_buf.tell():
                    with cur.copy(
                        "COPY ts_minute (organization_id, machine_id, sensor_type, minute, n, sum_value, min_value,"
                        " max_value, running_n) FROM STDIN"
                    ) as copy:
                        copy.write(minute_buf.getvalue())
            conn.commit()
            written += pending
            pending = 0
            for buf in (readings_buf, minute_buf):
                buf.seek(0)
                buf.truncate()

        for k in range(p.ticks):
            t = start_ts + k * p.interval_s
            ts = datetime.fromtimestamp(t, UTC)
            ts_text = ts.isoformat()
            minute = ts.replace(second=0).isoformat()
            if minute != current_minute:
                if current_minute is not None:
                    flush_minute(current_minute)
                current_minute = minute
            seq = round(t * 1000) // interval_ms
            for i, sim in enumerate(sims):
                state, readings = sim.step(t, p.interval_s, healthy)
                running = 1 if state is MachineRunState.RUNNING else 0
                org, machine = ids[i]
                sensors = sim.spec.sensors
                for sensor, (value, quality) in readings.items():
                    if sensor not in sensors or quality is ReadingQuality.BAD:
                        continue
                    v = round(value, 4)
                    readings_buf.write(f"{org}\t{machine}\t{sensor}\t{ts_text}\t{seq}\t{v!r}\tGOOD\n")
                    pending += 1
                    a = agg.get((i, sensor))
                    if a is None:
                        agg[(i, sensor)] = [1, v, v, v, running]
                    else:
                        a[0] += 1
                        a[1] += v
                        a[2] = min(a[2], v)
                        a[3] = max(a[3], v)
                        a[4] += running
            if pending >= FLUSH_ROWS:
                copy_out()
        if current_minute is not None:
            flush_minute(current_minute)
        copy_out()
    return written, minute_rows, counts


def describe(p: BackfillPlan, fleet: Sequence[MachineSpec]) -> dict[str, object]:
    sensors = sum(len(s.sensors) for s in fleet)
    return {
        "start": p.start.isoformat(),
        "end": p.end.isoformat(),
        "interval_s": p.interval_s,
        "ticks": p.ticks,
        "machines": len(fleet),
        "sensors": sensors,
        "expected_readings": sensors * p.ticks,  # before BAD-quality readings are dropped (about 0.05 %)
        "orgs": len({s.info.org_id for s in fleet}),
    }
