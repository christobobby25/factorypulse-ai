"""Synthetic operating history for the dashboards (M7): hourly production metrics per line, then SHIFT and DAY
rollups through the same SQL the correlator's timer runs.

Live HOUR rows come from telemetry and batches (``rollup_hours``). A fresh demo stack has neither for the past
weeks, so ``fp-seed seed`` writes this history (``--history-days``, default 14): deterministic per line, with
three shifts on weekdays and two at weekends, short unplanned stops, a slow-running line and one line whose
availability degrades over the last days. It stops ``LIVE_HOURS`` before now so live rollups own the recent hours.
Test and evaluation fixtures call ``seed_database`` only, so they never see it.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from factorypulse.domain.production import PERIOD_ROLLUP_SQL

LIVE_HOURS = 3
NS = uuid.UUID("6f1c7d9e-2b0a-4c55-9a51-4d3f6a7e2c10")


@dataclass(frozen=True)
class _Line:
    id: uuid.UUID
    org: uuid.UUID
    code: str  # factory code + line code: stable across reseeds
    target: int
    tz: str
    scope: str


def _lines(conn: Connection) -> list[_Line]:
    rows = conn.execute(
        text("""SELECT pl.id, pl.organization_id, f.code || '-' || pl.code AS code, pl.target_units_per_hour,
                       f.timezone, pl.scope_path::text
                FROM production_lines pl JOIN departments d ON d.id = pl.department_id
                JOIN factories f ON f.id = d.factory_id
                WHERE pl.archived_at IS NULL ORDER BY 3""")
    )
    return [_Line(r[0], r[1], r[2], int(r[3]), r[4], r[5]) for r in rows]


def _clip(v: float) -> float:
    return max(0.0, min(1.0, v))


def seed_history(conn: Connection, days: int = 14, seed: int = 42, now: datetime | None = None) -> dict[str, int]:
    end = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0) - timedelta(hours=LIVE_HOURS)
    start = end - timedelta(days=days)
    lines = _lines(conn)
    # Characters: one line runs slow (performance), one degrades over the last 3 days (availability).
    slow = {ln.code for i, ln in enumerate(lines) if i % 7 == 3}
    degrading = {ln.code for i, ln in enumerate(lines) if i % 7 == 5}
    rows = []
    for ln in lines:
        rng = random.Random(f"{seed}:{ln.code}")  # noqa: S311 - simulation, not security
        tz = ZoneInfo(ln.tz)
        stop_left = 0
        h = start
        while h < end:
            local = h.astimezone(tz)
            weekend = local.weekday() >= 5
            if weekend and (local.hour >= 22 or local.hour < 6):  # no night shift at weekends
                h += timedelta(hours=1)
                continue
            a = _clip(rng.gauss(0.92, 0.03))
            if stop_left == 0 and rng.random() < 0.02:
                stop_left = rng.randint(1, 3)  # an unplanned stop of 1-3 hours
            if stop_left:
                a = _clip(rng.uniform(0.15, 0.55))
                stop_left -= 1
            if ln.code in degrading:
                hours_left = (end - h).total_seconds() / 3600
                if hours_left < 72:
                    a = _clip(a - 0.25 * (1 - hours_left / 72))
            p = _clip(rng.gauss(0.82 if ln.code in slow else 0.93, 0.03))
            q = _clip(rng.gauss(0.982, 0.006))
            produced = round(ln.target * a * p)
            scrapped = round(produced * (1 - q))
            oee = a * p * ((produced - scrapped) / produced) if produced else None
            rows.append(
                {
                    "id": uuid.uuid5(NS, f"{ln.id}:{h.isoformat()}"),
                    "org": ln.org,
                    "line": ln.id,
                    "ps": h,
                    "produced": produced,
                    "target": ln.target,
                    "scrapped": scrapped,
                    "a": round(a, 4),
                    "p": round(p, 4),
                    "q": round((produced - scrapped) / produced, 4) if produced else None,
                    "oee": round(oee, 4) if oee is not None else None,
                    "down": round((1 - a) * 60),
                    "scope": ln.scope,
                }
            )
            h += timedelta(hours=1)
    counts = {"hour_rows": 0, "period_rows": 0}
    for org in sorted({ln.org for ln in lines}):
        conn.execute(
            text("SELECT set_config('app.org_id', :o, true), set_config('app.is_platform_admin', 'false', true)"),
            {"o": str(org)},
        )
        mine = [r for r in rows if r["org"] == org]
        if mine:
            conn.execute(
                text("""INSERT INTO production_metrics (id, organization_id, line_id, period_start, granularity,
                            units_produced, units_target, units_scrapped, availability, performance, quality, oee,
                            downtime_minutes, computed_at, scope_path)
                        VALUES (:id, :org, :line, :ps, 'HOUR', :produced, :target, :scrapped, :a, :p, :q, :oee,
                                :down, now(), CAST(:scope AS ltree))
                        ON CONFLICT (organization_id, line_id, granularity, period_start) DO NOTHING"""),
                mine,
            )
        counts["hour_rows"] += len(mine)
        # Periods from the first local day boundary on (the rollup SQL drops partial leading periods).
        result = conn.execute(PERIOD_ROLLUP_SQL, {"org": org, "start": start, "end": end + timedelta(hours=LIVE_HOURS)})
        counts["period_rows"] += int(result.rowcount or 0)
    return counts
