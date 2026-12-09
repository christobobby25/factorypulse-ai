"""Helpers that drive the real processor → persistence → correlator path against the test database."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from factorypulse.bus.postgres import PgConsumer
from factorypulse.incidents.correlator import QUEUE, handle_anomaly
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.scenarios import Injection
from factorypulse.stream.persist import load_registry, persist_outputs
from factorypulse.stream.processor import DetectedAnomaly, StreamProcessor
from factorypulse.timeseries.store import PostgresTimeSeriesStore

CLEAN_SQL = (
    "UPDATE machine_anomalies SET incident_id = NULL",
    "TRUNCATE incidents, machine_anomalies, machine_state, ts_readings, ts_minute CASCADE",
    "DELETE FROM bus_messages",
)


def run(worker_url: str, body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = create_async_engine(worker_url)
        try:
            await body(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(main())


async def simulate(
    sm: async_sessionmaker[AsyncSession],
    fleet: list[MachineSpec],
    injections: list[Injection],
    duration_s: int,
    *,
    start: datetime,
    store_all: bool = False,
    correlate: bool = False,
) -> tuple[StreamProcessor, list[DetectedAnomaly]]:
    """Run the processor over a simulated period and persist its outputs, as the stream worker does."""
    async with sm() as s, s.begin():
        registry = await load_registry(s)
    proc = StreamProcessor(registry)
    sim = Simulator(fleet, seed=7, start=start, injections=injections)
    found: list[DetectedAnomaly] = []
    store = PostgresTimeSeriesStore()
    for tick in sim.ticks(duration_s):
        out = []
        for msg in tick.messages:
            out += proc.process(msg, tick.ts)
        out += proc.advance_watermark(tick.ts)
        found += out
        async with sm() as s, s.begin():
            await persist_outputs(s, out, proc.take_dirty_states())
            if store_all or tick.ts.second == 0:
                await store.write(s, tick.messages)
    if correlate:
        await PgConsumer(sm, QUEUE, handle_anomaly).drain()
    return proc, found


def seeded_fleet(owner_url: str, org_slug: str = "acme-precision") -> list[MachineSpec]:
    """The seeded fleet only: other test modules add factories (codes ``INT*``) to the shared database."""
    from sqlalchemy import create_engine

    from factorypulse.simulator.fleet import load_fleet

    engine = create_engine(owner_url)
    with engine.connect() as conn:
        fleet = load_fleet(conn, org_slug=org_slug)
    engine.dispose()
    return [m for m in fleet if not m.factory_code.startswith("INT")]
