"""Event Hubs consumers: the stream processor (consumer group ``stream-processor``) and the time-series sink
(consumer group ``ts-sink``, the local stand-in for ADX's native Event Hubs ingestion).

Both checkpoint to blob storage (Azurite locally) after their batch is durably written, so a crash re-reads
at most one batch. Re-reads are harmless: ``seq`` high-water marks, ``ON CONFLICT`` keys and deterministic
anomaly ids make every write idempotent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.eventhub import EventData
from azure.eventhub.aio import EventHubConsumerClient, PartitionContext
from azure.eventhub.extensions.checkpointstoreblobaio import BlobCheckpointStore
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.core.config import Settings
from factorypulse.core.db import make_async_engine
from factorypulse.core.telemetry import property_traceparent
from factorypulse.events.models import MachineTelemetry
from factorypulse.stream import clients
from factorypulse.stream.persist import load_registry, persist_outputs
from factorypulse.stream.processor import StreamProcessor
from factorypulse.timeseries.store import PostgresTimeSeriesStore

log = logging.getLogger(__name__)
LIVE_SKEW_S = 120  # event time this close to now counts as a live stream
REGISTRY_REFRESH_S = 60


def worker_sessionmaker(settings: Settings) -> async_sessionmaker[AsyncSession]:
    engine = make_async_engine(settings.worker_database_url, settings, pool_size=5)
    return async_sessionmaker(engine, expire_on_commit=False)


async def ensure_checkpoint_container(settings: Settings) -> None:
    async with clients.blob_service(settings) as svc:
        container = svc.get_container_client(settings.checkpoint_container)
        with contextlib.suppress(ResourceExistsError):  # several services may race to create it
            await container.create_container()


def stale_partitions(checkpoints: dict[str, int], last_sequence: dict[str, int]) -> set[str]:
    """Partitions whose checkpoint is ahead of the newest event: the hub was recreated (an Event Hubs emulator
    restart does this every time), so sequence numbers started again from zero. Resuming from such a checkpoint
    would silently wait for events that will not arrive until the counter catches up."""
    return {pid for pid, seq in checkpoints.items() if pid in last_sequence and seq > last_sequence[pid]}


async def reconcile_checkpoints(settings: Settings, group: str, default_position: Any) -> Any:
    """Drop stale checkpoints and return the starting position: such partitions are read from their start, since
    everything in them arrived after the reset. Returns ``default_position`` unchanged when nothing is stale."""
    client = clients.consumer(settings, group)
    async with client:
        pids = await client.get_partition_ids()
        last = {pid: (await client.get_partition_properties(pid))["last_enqueued_sequence_number"] for pid in pids}
    namespace = clients.namespace_host(settings)
    store = clients.checkpoint_store(settings)
    async with store:
        checkpoints = {
            c["partition_id"]: int(c["sequence_number"])
            for c in await store.list_checkpoints(namespace, settings.eventhub_name, group)
            if c.get("sequence_number") is not None
        }
    stale = stale_partitions(checkpoints, last)
    if not stale:
        return default_position
    async with clients.blob_service(settings) as svc:
        container = svc.get_container_client(settings.checkpoint_container)
        for pid in stale:
            # Blob layout of azure-eventhub-checkpointstoreblob: <namespace>/<hub>/<group>/checkpoint/<partition>.
            name = f"{namespace}/{settings.eventhub_name}/{group}/checkpoint/{pid}".lower()
            with contextlib.suppress(ResourceNotFoundError):
                await container.delete_blob(name)
    log.warning(
        "event hub was reset: stale checkpoints dropped",
        extra={"consumer_group": group, "partitions": sorted(stale), "checkpoints": checkpoints, "last": last},
    )
    return {pid: ("-1" if pid in stale else default_position) for pid in pids}


def _consumer(settings: Settings, group: str) -> tuple[EventHubConsumerClient, BlobCheckpointStore]:
    """A load-balancing consumer plus its checkpoint store; the caller closes both."""
    store = clients.checkpoint_store(settings)
    return clients.consumer(settings, group, store), store


TELEMETRY_BATCH = TypeAdapter(list[MachineTelemetry])


def _parse(
    events: list[EventData], stats: dict[str, int]
) -> list[tuple[MachineTelemetry, datetime | None, str | None]]:
    out: list[tuple[MachineTelemetry, datetime | None, str | None]] = []
    for ev in events:
        try:
            body = ev.body_as_str()
            traceparent = property_traceparent(ev.properties)
            if body.lstrip().startswith("["):  # gateway batch (M10): a JSON array of machine messages
                out.extend((m, ev.enqueued_time, traceparent) for m in TELEMETRY_BATCH.validate_json(body))
            else:
                out.append((MachineTelemetry.model_validate_json(body), ev.enqueued_time, traceparent))
        except (ValidationError, ValueError) as exc:
            # Event Hubs has no dead-letter queue; malformed events are counted, logged and skipped.
            stats["invalid"] += 1
            log.warning("invalid telemetry event", extra={"error": str(exc)[:300], "offset": ev.offset})
    return out


def idle_watermark(clock: tuple[datetime, float], had_events: bool, now: datetime | None = None) -> datetime:
    """Event-time watermark for one partition.

    ``clock`` is (max event time seen, monotonic wall time when it was seen). While a *live* partition is quiet,
    event time keeps flowing with the wall clock, which is what lets silent machines be flagged OFFLINE. A replay
    (event time far from now) must not do that: its event time is unrelated to how long we wait between batches.
    """
    last_event, seen_at = clock
    if had_events:
        return last_event
    now = now or datetime.now(UTC)
    if abs((now - last_event).total_seconds()) > LIVE_SKEW_S:
        return last_event
    return min(last_event + timedelta(seconds=time.monotonic() - seen_at), now)


class StreamProcessorService:
    def __init__(
        self, settings: Settings, *, starting_position: Any = "@latest", consumer_group: str | None = None
    ) -> None:
        self.settings = settings
        self.consumer_group = consumer_group
        self.sessionmaker = worker_sessionmaker(settings)
        self.processor = StreamProcessor({})
        self.starting_position = starting_position
        self.stats = {"invalid": 0, "anomalies_new": 0, "batches": 0}
        # Per-partition event-time watermark, so a lagging partition never makes its machines look OFFLINE.
        self.partition_machines: dict[str, set[uuid.UUID]] = {}
        self.partition_clock: dict[str, tuple[datetime, float]] = {}  # (last event time, wall clock then)
        self._last_refresh = 0.0

    async def refresh_registry(self) -> None:
        async with self.sessionmaker() as session, session.begin():
            self.processor.update_registry(await load_registry(session))
        self._last_refresh = time.monotonic()

    async def on_batch(self, ctx: PartitionContext, events: list[EventData]) -> None:
        if time.monotonic() - self._last_refresh > REGISTRY_REFRESH_S:
            await self.refresh_registry()
        pid = ctx.partition_id
        machines = self.partition_machines.setdefault(pid, set())
        anomalies = []
        for msg, enqueued, traceparent in _parse(events, self.stats):
            machines.add(msg.machine_id)
            found = self.processor.process(msg, enqueued)
            for a in found:
                a.traceparent = traceparent
            anomalies += found
            last = self.partition_clock.get(pid)
            if last is None or msg.ts > last[0]:
                self.partition_clock[pid] = (msg.ts, time.monotonic())
        clock = self.partition_clock.get(pid)
        if clock is not None:
            anomalies += self.processor.advance_watermark(idle_watermark(clock, bool(events)), only=machines)
        states = self.processor.take_dirty_states()
        if anomalies or states:
            async with self.sessionmaker() as session, session.begin():
                self.stats["anomalies_new"] += await persist_outputs(session, anomalies, states)
        if events:
            await ctx.update_checkpoint(events[-1])
        self.stats["batches"] += 1

    async def run(self, stop: asyncio.Event) -> None:
        await ensure_checkpoint_container(self.settings)
        await self.refresh_registry()
        group = self.consumer_group or "stream-processor"
        position = await reconcile_checkpoints(self.settings, group, self.starting_position)
        client, store = _consumer(self.settings, group)
        log.info("stream processor started", extra={"machines": len(self.processor.trackers)})
        async with client:
            task = asyncio.create_task(
                client.receive_batch(
                    on_event_batch=self.on_batch,
                    max_batch_size=500,
                    max_wait_time=1.0,
                    starting_position=position,
                )
            )
            await stop.wait()
        task.cancel()
        await store.close()
        log.info("stream processor stopped", extra={**self.stats, **self.processor.stats.__dict__})


class TimeSeriesSinkService:
    def __init__(
        self, settings: Settings, *, starting_position: Any = "@latest", consumer_group: str | None = None
    ) -> None:
        self.settings = settings
        self.consumer_group = consumer_group
        self.sessionmaker = worker_sessionmaker(settings)
        self.store = PostgresTimeSeriesStore()
        self.starting_position = starting_position
        self.stats = {"invalid": 0, "readings_new": 0, "batches": 0}

    async def on_batch(self, ctx: PartitionContext, events: list[EventData]) -> None:
        if not events:
            return
        messages = [m for m, _, _ in _parse(events, self.stats)]
        async with self.sessionmaker() as session, session.begin():
            self.stats["readings_new"] += await self.store.write(session, messages)
        await ctx.update_checkpoint(events[-1])
        self.stats["batches"] += 1

    async def run(self, stop: asyncio.Event) -> None:
        await ensure_checkpoint_container(self.settings)
        group = self.consumer_group or "ts-sink"
        position = await reconcile_checkpoints(self.settings, group, self.starting_position)
        client, store = _consumer(self.settings, group)
        log.info("time-series sink started")
        async with client:
            task = asyncio.create_task(
                client.receive_batch(
                    on_event_batch=self.on_batch,
                    max_batch_size=1000,
                    max_wait_time=1.0,
                    starting_position=position,
                )
            )
            await stop.wait()
        task.cancel()
        await store.close()
        log.info("time-series sink stopped", extra=self.stats)


def utcnow() -> datetime:
    return datetime.now(UTC)
