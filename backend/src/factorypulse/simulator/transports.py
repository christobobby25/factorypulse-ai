"""Where simulated telemetry goes: Event Hubs (emulator or Azure), a JSON Lines file, or stdout.

Event Hubs: each machine maps to a fixed partition (stable hash of the machine id), which keeps each machine's
messages in order while letting one batch per partition carry many machines. CloudEvents attributes travel
as application properties (binary content mode), so the body stays compact.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import IO, Protocol

from azure.eventhub import EventData, EventDataBatch
from azure.eventhub.aio import EventHubProducerClient
from azure.eventhub.exceptions import EventDataSendError

from factorypulse.events.models import MachineTelemetry


class Transport(Protocol):
    async def send(self, messages: list[MachineTelemetry]) -> None: ...
    async def close(self) -> None: ...


class EventHubTransport:
    def __init__(self, connection_string: str, eventhub_name: str, *, max_events_per_s: float = 800) -> None:
        # One throughput unit (and the emulator) accepts ~1000 events/s; going over gets the sender throttled with
        # 10 s back-offs, which stalls the stream long enough to look like machines going OFFLINE. Pace instead.
        self.max_events_per_s = max_events_per_s
        self._next_send = 0.0
        self.client = EventHubProducerClient.from_connection_string(connection_string, eventhub_name=eventhub_name)
        self.partitions: list[str] = []
        self.sent = 0
        self.throttled = 0

    async def send(self, messages: list[MachineTelemetry]) -> None:
        if not self.partitions:
            self.partitions = list(await self.client.get_partition_ids())
        groups: dict[str, list[MachineTelemetry]] = {}
        for m in messages:
            pid = self.partitions[m.machine_id.int % len(self.partitions)]
            groups.setdefault(pid, []).append(m)
        for pid, group in groups.items():
            batch = await self.client.create_batch(partition_id=pid)
            for m in group:
                event = EventData(m.model_dump_json())
                event.content_type = "application/json"
                event.properties = {
                    "ce_specversion": "1.0",
                    "ce_type": MachineTelemetry.TYPE,
                    "ce_id": str(m.event_id),
                    "ce_source": "/factorypulse/simulator",
                    "orgid": str(m.org_id),
                    "ingress_path": "gateway",
                }
                try:
                    batch.add(event)
                except ValueError:  # batch full: flush and continue
                    await self._send(batch)
                    batch = await self.client.create_batch(partition_id=pid)
                    batch.add(event)
            await self._send(batch)
        self.sent += len(messages)

    async def _send(self, batch: EventDataBatch) -> None:
        if self.max_events_per_s:
            now = time.monotonic()
            if self._next_send > now:
                await asyncio.sleep(self._next_send - now)
            self._next_send = max(now, self._next_send) + len(batch) / self.max_events_per_s
        for attempt in range(6):
            try:
                await self.client.send_batch(batch)
                return
            except EventDataSendError as exc:  # throttled (server-busy): the service asks for a ~10 s back-off
                if "server-busy" not in str(exc) or attempt == 5:
                    raise
                self.throttled += 1
                await asyncio.sleep(10)

    async def close(self) -> None:
        await self.client.close()


class JsonLinesTransport:
    def __init__(self, path: Path | None) -> None:
        self.fh: IO[str] = path.open("w") if path else sys.stdout
        self.sent = 0

    async def send(self, messages: list[MachineTelemetry]) -> None:
        for m in messages:
            self.fh.write(m.model_dump_json() + "\n")
        self.sent += len(messages)

    async def close(self) -> None:
        if self.fh is not sys.stdout:
            self.fh.close()
