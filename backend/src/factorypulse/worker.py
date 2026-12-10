"""``fp-worker``: background workers.

    fp-worker stream-processor   # Event Hubs → windows/detectors → machine_state, anomalies (+ events)
    fp-worker ts-sink            # Event Hubs → time-series store
    fp-worker correlator         # anomalies → incidents (+ agent task requests); business rules; OEE rollups
    fp-worker agent              # agent tasks → agent runs (LangGraph + tool gateway) → approval requests
    fp-worker executor           # approved actions → work orders / shutdown records; approval expiry timer
    fp-worker all                # all of the above in one process (local development)

Add ``--from-beginning`` to read the event hub from its start instead of new events only.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal

from factorypulse.actions.executor import ExecutorService
from factorypulse.agents.runner import AgentRunner
from factorypulse.bus import make_consumer, run_relay
from factorypulse.core.config import get_settings
from factorypulse.core.logging import configure_logging
from factorypulse.core.telemetry import configure_from_settings, shutdown
from factorypulse.incidents import business
from factorypulse.incidents.correlator import QUEUE, handle_anomaly
from factorypulse.incidents.rollups import run_rollups
from factorypulse.stream.runner import StreamProcessorService, TimeSeriesSinkService, worker_sessionmaker

log = logging.getLogger("factorypulse.worker")
KINDS = ("stream-processor", "ts-sink", "correlator", "agent", "executor")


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
    if "agent" in kinds:
        tasks.append(AgentRunner(settings).run(stop))
    if "executor" in kinds:
        tasks.append(ExecutorService(sm, settings).run(stop))
    # Service Bus mode: forward this service's outbox rows (a no-op on the Postgres bus).
    tasks.append(run_relay(settings, sm, stop))
    await asyncio.gather(*tasks)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fp-worker", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("kind", choices=[*KINDS, "all"])
    parser.add_argument("--from-beginning", action="store_true")
    args = parser.parse_args(argv)
    settings = get_settings()
    service = f"factorypulse-{args.kind}"
    configure_logging(service, settings.log_level)
    configure_from_settings(settings, service)
    kinds = list(KINDS) if args.kind == "all" else [args.kind]
    try:
        asyncio.run(_main(kinds, args.from_beginning))
    finally:
        shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
