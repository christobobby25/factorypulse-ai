"""``fp-worker``: background workers.

    fp-worker stream-processor   # Event Hubs → windows/detectors → machine_state, anomalies (+ events)
    fp-worker ts-sink            # Event Hubs → time-series store
    fp-worker correlator         # anomalies → incidents (+ agent task requests)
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
from factorypulse.bus.postgres import PgConsumer
from factorypulse.core.config import get_settings
from factorypulse.core.logging import configure_logging
from factorypulse.incidents.correlator import QUEUE, handle_anomaly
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
    if "correlator" in kinds:
        tasks.append(PgConsumer(worker_sessionmaker(settings), QUEUE, handle_anomaly).run(stop))
    if "agent" in kinds:
        tasks.append(AgentRunner(settings).run(stop))
    if "executor" in kinds:
        tasks.append(ExecutorService(worker_sessionmaker(settings)).run(stop))
    await asyncio.gather(*tasks)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fp-worker", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("kind", choices=[*KINDS, "all"])
    parser.add_argument("--from-beginning", action="store_true")
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(f"factorypulse-{args.kind}", settings.log_level)
    kinds = list(KINDS) if args.kind == "all" else [args.kind]
    asyncio.run(_main(kinds, args.from_beginning))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
