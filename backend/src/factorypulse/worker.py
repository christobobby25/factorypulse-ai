"""``fp-worker``: background workers.

    fp-worker stream-processor   # Event Hubs → windows/detectors → machine_state, anomalies (+ events)
    fp-worker ts-sink            # Event Hubs → time-series store
    fp-worker correlator         # anomalies → incidents (+ agent task requests); business rules; OEE rollups;
                                 # in-app notifications (M9)
    fp-worker agent              # agent tasks → agent runs (LangGraph + tool gateway) → approval requests
    fp-worker executor           # approved actions → work orders / shutdown records; approval expiry timer
    fp-worker simulator          # simulator runs requested in the web app → telemetry in real time (M8)
    fp-worker simulator --drain  # run every queued simulator run, then exit (the scheduled Container Apps Job)
    fp-worker all                # all of the above in one process (local development)

Add ``--from-beginning`` to read the event hub from its start instead of new events only.

Every process records a heartbeat per worker kind in ``worker_heartbeats`` (System Monitoring, M8).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import socket
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.actions.executor import ExecutorService
from factorypulse.agents.runner import AgentRunner
from factorypulse.bus import make_consumer, run_relay
from factorypulse.core.config import Settings, get_settings
from factorypulse.core.logging import configure_logging
from factorypulse.core.telemetry import configure_from_settings, shutdown
from factorypulse.domain import notifications
from factorypulse.incidents import business
from factorypulse.incidents.correlator import QUEUE, handle_anomaly
from factorypulse.incidents.rollups import run_rollups
from factorypulse.simulator.runner import SimulatorRunner
from factorypulse.stream.runner import StreamProcessorService, TimeSeriesSinkService, worker_sessionmaker

log = logging.getLogger("factorypulse.worker")
KINDS = ("stream-processor", "ts-sink", "correlator", "agent", "executor", "simulator")
HEARTBEAT_S = 30


async def heartbeat(sm: async_sessionmaker[AsyncSession], kinds: list[str], stop: asyncio.Event) -> None:
    """Upsert one row per kind every ``HEARTBEAT_S``; remove them on a clean shutdown."""
    instance = f"{socket.gethostname()}:{os.getpid()}"
    started = datetime.now(UTC)
    upsert = text("""INSERT INTO worker_heartbeats (worker, instance, started_at, last_seen_at)
                     VALUES (:worker, :instance, :started, now())
                     ON CONFLICT (worker, instance) DO UPDATE SET last_seen_at = now()""")
    try:
        while not stop.is_set():
            try:
                async with sm() as session, session.begin():
                    for kind in kinds:
                        await session.execute(upsert, {"worker": kind, "instance": instance, "started": started})
            except Exception:  # monitoring must never take a worker down
                log.warning("heartbeat failed", exc_info=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), HEARTBEAT_S)
    finally:
        with contextlib.suppress(Exception):
            async with sm() as session, session.begin():
                await session.execute(
                    text("DELETE FROM worker_heartbeats WHERE instance = :instance"), {"instance": instance}
                )


async def _main(kinds: list[str], from_beginning: bool) -> None:
    settings = get_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    position = "-1" if from_beginning else "@latest"
    tasks = []
    if "stream-processor" in kinds:
        tasks.append(StreamProcessorService(settings, starting_position=position).run(stop))
    if "ts-sink" in kinds:
        tasks.append(TimeSeriesSinkService(settings, starting_position=position).run(stop))
    sm = worker_sessionmaker(settings)
    if "correlator" in kinds:
        tasks.append(make_consumer(settings, sm, QUEUE, handle_anomaly).run(stop))
        tasks.append(make_consumer(settings, sm, business.QUEUE, business.handle_signal).run(stop))
        tasks.append(run_rollups(sm, stop))
        tasks.append(make_consumer(settings, sm, notifications.QUEUE, notifications.handle_event).run(stop))
    if "agent" in kinds:
        tasks.append(AgentRunner(settings).run(stop))
    if "executor" in kinds:
        tasks.append(ExecutorService(sm, settings).run(stop))
    if "simulator" in kinds:
        tasks.append(SimulatorRunner(settings).run(stop))
    tasks.append(heartbeat(sm, kinds, stop))
    # Service Bus mode: forward this service's outbox rows (a no-op on the Postgres bus).
    tasks.append(run_relay(settings, sm, stop))
    await asyncio.gather(*tasks)


async def _drain(settings: Settings) -> None:
    runner = SimulatorRunner(settings)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    try:
        n = 0
        while not stop.is_set() and await runner.run_one(stop):
            n += 1
        log.info("simulator drain finished", extra={"runs": n})
    finally:
        await runner.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fp-worker", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("kind", choices=[*KINDS, "all"])
    parser.add_argument("--from-beginning", action="store_true")
    parser.add_argument("--drain", action="store_true", help="simulator only: run queued runs, then exit")
    args = parser.parse_args(argv)
    if args.drain and args.kind != "simulator":
        parser.error("--drain applies to the simulator worker only")
    settings = get_settings()
    service = f"factorypulse-{args.kind}"
    configure_logging(service, settings.log_level)
    configure_from_settings(settings, service)
    kinds = list(KINDS) if args.kind == "all" else [args.kind]
    try:
        if args.drain:
            asyncio.run(_drain(settings))
        else:
            asyncio.run(_main(kinds, args.from_beginning))
    finally:
        shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
