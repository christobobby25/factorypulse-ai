"""OEE rollups (doc 02 production_metrics): a timer in the correlator worker. HOUR rows come from telemetry and
batches; SHIFT and DAY rows from the HOUR rows (factory-local periods, M7).

Every ``INTERVAL`` the worker recomputes the trailing ``LOOKBACK`` hours for each active tenant, one transaction
per tenant under that tenant's context. The upsert is idempotent, so late telemetry and late batches are folded
in on the next pass, and overlapping passes (several replicas) converge on the same rows.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.core.db import set_tenant_context
from factorypulse.domain.production import rollup_hours, rollup_periods

log = logging.getLogger(__name__)
INTERVAL_S = 300.0
LOOKBACK = timedelta(hours=3)


async def rollup_all(
    sessionmaker: async_sessionmaker[AsyncSession], now: datetime | None = None, lookback: timedelta = LOOKBACK
) -> dict[uuid.UUID, int]:
    end = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    start = end - lookback - timedelta(hours=1)
    async with sessionmaker() as session:
        orgs = list((await session.execute(text("SELECT tenant_ids()"))).scalars())
    out: dict[uuid.UUID, int] = {}
    for org in orgs:
        try:
            async with sessionmaker() as session, session.begin():
                await set_tenant_context(session, org_id=org, actor_type="SYSTEM")
                out[org] = await rollup_hours(session, org, start, end)
                out[org] += await rollup_periods(session, org, start, end)
        except Exception:
            log.exception("rollup failed", extra={"org_id": str(org)})
    return out


async def run_rollups(sessionmaker: async_sessionmaker[AsyncSession], stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            counts = await rollup_all(sessionmaker)
            log.info("production metrics rolled up", extra={"rows": sum(counts.values()), "tenants": len(counts)})
        except Exception:
            log.exception("rollup pass failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=INTERVAL_S)
