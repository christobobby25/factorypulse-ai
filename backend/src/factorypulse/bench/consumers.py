"""Consumer capacity (M10): how many messages per second the stream-processor and the ts-sink handle, without the
Event Hubs emulator in front of them.

The emulator accepts about 1 MB/s, like one Azure throughput unit, so 5,000 msg/s (about 3 MB/s) cannot pass
through it locally (docs/benchmarks.md §4). This harness feeds the services' real batch handlers
(``StreamProcessorService.on_batch`` and ``TimeSeriesSinkService.on_batch``: parsing, detection, persistence,
time-series writes) with the events the gateway would send: gateway batches (``per_event`` messages each), split
over the hub's partitions by machine, in batches of the size the consumers request from Event Hubs. Each replica
is its own process owning every ``replicas``-th partition, as Event Hubs load balancing assigns them.

Events are generated before the clock starts, so the numbers are consumer time only. The consumers are fed as a
backlog (full batches), which is the capacity question: can they drain 5,000 msg/s faster than it arrives?
"""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from typing import Any

from azure.eventhub import EventData

from factorypulse.core.config import get_settings
from factorypulse.core.db import make_sync_engine
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import load_fleet

BATCH_EVENTS = {"stream-processor": 500, "ts-sink": 1000}  # max_batch_size in stream/runner.py


class _Partition:
    """Stands in for the Event Hubs ``PartitionContext`` (checkpoints are not part of this measurement)."""

    def __init__(self, partition_id: str) -> None:
        self.partition_id = partition_id

    async def update_checkpoint(self, event: Any = None) -> None:
        return None


def _events(messages: list[Any], per_event: int) -> list[EventData]:
    out = []
    for i in range(0, len(messages), per_event):
        chunk = messages[i : i + per_event]
        body = (
            chunk[0].model_dump_json() if len(chunk) == 1 else "[" + ",".join(m.model_dump_json() for m in chunk) + "]"
        )
        out.append(EventData(body))
    return out


def _replica(
    role: str,
    replica: int,
    replicas: int,
    partitions: int,
    ticks: int,
    start: datetime,
    per_event: int,
    barrier: Any,
) -> dict[str, Any]:
    from factorypulse.stream.runner import StreamProcessorService, TimeSeriesSinkService

    settings = get_settings()
    with make_sync_engine(settings.database_owner_url, settings).connect() as conn:
        fleet = load_fleet(conn)
    owned = {p for p in range(partitions) if p % replicas == replica}
    mine = [m for m in fleet if m.info.machine_id.int % partitions in owned]
    # Generate first: per partition, the events in arrival order, then cut into consumer batches.
    per_partition: dict[int, list[EventData]] = {p: [] for p in owned}
    messages = 0
    for tick in Simulator(mine, seed=11, start=start, interval_s=1.0).ticks(ticks):
        groups: dict[int, list[Any]] = {}
        for m in tick.messages:
            groups.setdefault(m.machine_id.int % partitions, []).append(m)
        for p, msgs in groups.items():
            per_partition[p] += _events(msgs, per_event)
            messages += len(msgs)
    size = BATCH_EVENTS[role]
    batches = {p: [evs[i : i + size] for i in range(0, len(evs), size)] for p, evs in per_partition.items()}

    async def run() -> float:
        service: Any = (
            StreamProcessorService(settings) if role == "stream-processor" else TimeSeriesSinkService(settings)
        )
        if role == "stream-processor":
            await service.refresh_registry()

        async def partition(p: int) -> None:
            ctx = _Partition(str(p))
            for batch in batches[p]:
                await service.on_batch(ctx, batch)

        barrier.wait()
        started = time.perf_counter()
        await asyncio.gather(*(partition(p) for p in owned))
        elapsed = time.perf_counter() - started
        await service.sessionmaker.kw["bind"].dispose()
        return elapsed

    elapsed = asyncio.run(run())
    return {
        "role": role,
        "replica": replica,
        "partitions": sorted(owned),
        "machines": len(mine),
        "messages": messages,
        "seconds": round(elapsed, 2),
        "msg_per_s": round(messages / elapsed),
    }


def run(
    roles: list[str], replicas: int, ticks: int, start: datetime, per_event: int = 10, partitions: int = 8
) -> dict[str, Any]:
    jobs = [(role, r) for role in roles for r in range(replicas)]
    ctx = mp.get_context("spawn")
    with ctx.Manager() as manager, ProcessPoolExecutor(max_workers=len(jobs), mp_context=ctx) as pool:
        barrier = manager.Barrier(len(jobs))
        futures = [
            pool.submit(_replica, role, r, replicas, partitions, ticks, start, per_event, barrier) for role, r in jobs
        ]
        results = [f.result() for f in futures]
    summary = {}
    for role in roles:
        rs = [r for r in results if r["role"] == role]
        total = sum(r["messages"] for r in rs)
        slowest = max(r["seconds"] for r in rs)
        summary[role] = {
            "replicas": replicas,
            "messages": total,
            "seconds": slowest,
            "msg_per_s": round(total / slowest),
            "readings_per_s": round(total * 5 / slowest),
        }
    return {
        "start": start.isoformat(),
        "ticks": ticks,
        "per_event": per_event,
        "partitions": partitions,
        "summary": summary,
        "replicas": results,
    }
