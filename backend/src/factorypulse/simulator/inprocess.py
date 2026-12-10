"""Run simulated telemetry straight through the stream processor, persistence and the correlator, without
Event Hubs. Used by tests and by ``fp-demo``; the Event Hubs path is exercised by the M2 end-to-end test and
``fp-sim run``. The processing code is the same either way."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.bus.postgres import PgConsumer
from factorypulse.core import telemetry
from factorypulse.incidents.correlator import QUEUE, handle_anomaly
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.scenarios import Injection
from factorypulse.stream.persist import load_registry, persist_outputs
from factorypulse.stream.processor import DetectedAnomaly, StreamProcessor
from factorypulse.timeseries.store import PostgresTimeSeriesStore


async def simulate(
    sm: async_sessionmaker[AsyncSession],
    fleet: list[MachineSpec],
    injections: list[Injection],
    duration_s: int,
    *,
    start: datetime,
    store_all: bool = False,
    correlate: bool = False,
    seed: int = 7,
) -> tuple[StreamProcessor, list[DetectedAnomaly]]:
    """Process ``duration_s`` of simulated telemetry and persist the outputs, as the stream worker does.
    Readings are stored once a minute unless ``store_all``."""
    async with sm() as s, s.begin():
        registry = await load_registry(s)
    proc = StreamProcessor(registry)
    sim = Simulator(fleet, seed=seed, start=start, injections=injections)
    found: list[DetectedAnomaly] = []
    store = PostgresTimeSeriesStore()
    for tick in sim.ticks(duration_s):
        # One root span per tick plays the part of the gateway's send span on the Event Hubs path.
        with telemetry.span("simulator.tick", parent=False, attributes={"simulator.ts": tick.ts.isoformat()}):
            traceparent = telemetry.current_traceparent()
            out = []
            for msg in tick.messages:
                out += proc.process(msg, tick.ts)
            for a in out:
                a.traceparent = traceparent
            out += proc.advance_watermark(tick.ts)
            found += out
            async with sm() as s, s.begin():
                await persist_outputs(s, out, proc.take_dirty_states(), live=False)
                if store_all or tick.ts.second == 0:
                    await store.write(s, tick.messages)
    if correlate:
        await PgConsumer(sm, QUEUE, handle_anomaly).drain()
    return proc, found
