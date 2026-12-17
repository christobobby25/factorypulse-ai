"""Where simulated telemetry goes: Event Hubs (emulator or Azure), IoT Hub (tier B), a JSON Lines file, or stdout.

Event Hubs: each machine maps to a fixed partition (stable hash of the machine id), which keeps each machine's
messages in order while letting one batch per partition carry many machines. CloudEvents attributes travel
as application properties (binary content mode), so the body stays compact. Each partition batch is sent in a
producer span whose W3C ``traceparent`` rides along on every event, which is where an end-to-end trace starts.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import IO, Any, Protocol
from urllib.parse import quote

import httpx
from azure.eventhub import EventData, EventDataBatch
from azure.eventhub.exceptions import EventDataSendError
from opentelemetry.trace import SpanKind

from factorypulse.core import telemetry
from factorypulse.core.azure import IOTHUB_SCOPE, TokenCache
from factorypulse.core.config import Settings
from factorypulse.events.models import MachineTelemetry
from factorypulse.stream import clients


class Transport(Protocol):
    async def send(self, messages: list[MachineTelemetry]) -> None: ...
    async def close(self) -> None: ...


class EventHubTransport:
    def __init__(self, settings: Settings, *, max_events_per_s: float = 800, per_event: int = 1) -> None:
        # One throughput unit (and the emulator) accepts ~1000 events/s; going over gets the sender throttled with
        # 10 s back-offs, which stalls the stream long enough to look like machines going OFFLINE. Pace instead.
        # ``per_event`` > 1 is gateway batching (M10): one event carries a JSON array of up to that many machine
        # messages from the same partition, so a large fleet fits the events/s limit (doc 04 §2.3).
        self.max_events_per_s = max_events_per_s
        self.per_event = max(1, per_event)
        self._next_send = 0.0
        self.eventhub_name = settings.eventhub_name
        self.client = clients.producer(settings)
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
            with telemetry.span(
                f"send {self.eventhub_name}",
                parent=False,
                kind=SpanKind.PRODUCER,
                attributes={
                    "messaging.system": "eventhubs",
                    "messaging.destination.name": self.eventhub_name,
                    "messaging.destination.partition.id": pid,
                    "messaging.batch.message_count": len(group),
                },
            ):
                await self._send_group(pid, group, telemetry.current_traceparent())
        self.sent += len(messages)

    async def _send_group(self, pid: str, group: list[MachineTelemetry], traceparent: str | None) -> None:
        batch = await self.client.create_batch(partition_id=pid)
        for chunk in (group[i : i + self.per_event] for i in range(0, len(group), self.per_event)):
            m = chunk[0]
            if len(chunk) == 1:
                event = EventData(m.model_dump_json())
                event_id = str(m.event_id)
            else:  # gateway batch: a JSON array; its id is derived from its members, so a resend has the same id
                event = EventData("[" + ",".join(x.model_dump_json() for x in chunk) + "]")
                event_id = str(uuid.uuid5(m.event_id, f"batch:{len(chunk)}:{chunk[-1].event_id}"))
            event.content_type = "application/json"
            event.properties = {
                "ce_specversion": "1.0",
                "ce_type": MachineTelemetry.TYPE,
                "ce_id": event_id,
                "ce_source": "/factorypulse/simulator",
                "orgid": str(m.org_id),  # every member shares the partition, not necessarily the organization
                "ingress_path": "gateway",
                **({"fp_batch": len(chunk)} if len(chunk) > 1 else {}),
                **({"traceparent": traceparent} if traceparent else {}),
            }
            try:
                batch.add(event)
            except ValueError:  # batch full: flush and continue
                await self._send(batch)
                batch = await self.client.create_batch(partition_id=pid)
                batch.add(event)
        await self._send(batch)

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


class IoTHubTransport:
    """Tier B: telemetry to IoT Hub over its HTTPS device API (ADR-0005 gateway path), which needs no device SDK.

    The simulator acts as one field gateway (``device_id``) forwarding many machines' messages, as an OPC UA or
    MQTT gateway would. Its device identity is created on first use through the registry REST API with the
    simulator's managed identity (*IoT Hub Registry Contributor*, granted by infra/envs/free); messages are then
    sent with the device's own SAS token, in batches. Readers consume IoT Hub's built-in Event Hubs-compatible
    endpoint, where the application properties (CloudEvents attributes, ``traceparent``) arrive unchanged.
    """

    REGISTRY_API = "2021-04-12"
    DEVICE_API = "2020-03-13"
    BATCH = 100  # well under the 256 KB batch limit for typical messages
    SAS_TTL_S = 3600

    def __init__(
        self,
        hostname: str,
        *,
        device_id: str = "fp-sim-gateway",
        registry_token: Callable[[], Awaitable[str]] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.hostname = hostname
        self.device_id = device_id
        self.registry_token = registry_token or TokenCache(IOTHUB_SCOPE).aget
        self.client = httpx.AsyncClient(base_url=f"https://{hostname}", timeout=30, transport=transport)
        self._key: bytes | None = None
        self._sas: tuple[str, float] | None = None
        self.sent = 0

    async def _device_key(self) -> bytes:
        if self._key is None:
            headers = {"Authorization": f"Bearer {await self.registry_token()}"}
            path = f"/devices/{self.device_id}"
            params = {"api-version": self.REGISTRY_API}
            r = await self.client.put(
                path,
                params=params,
                headers=headers,
                json={"deviceId": self.device_id, "authentication": {"type": "sas"}},
            )
            if r.status_code == 409:  # already registered
                r = await self.client.get(path, params=params, headers=headers)
            r.raise_for_status()
            self._key = base64.b64decode(r.json()["authentication"]["symmetricKey"]["primaryKey"])
        return self._key

    async def _sas_token(self) -> str:
        now = time.time()
        if self._sas is None or self._sas[1] - now < 300:
            expiry = int(now + self.SAS_TTL_S)
            resource = quote(f"{self.hostname}/devices/{self.device_id}", safe="")
            sig = hmac.new(await self._device_key(), f"{resource}\n{expiry}".encode(), hashlib.sha256).digest()
            token = (
                f"SharedAccessSignature sr={resource}&sig={quote(base64.b64encode(sig).decode(), safe='')}&se={expiry}"
            )
            self._sas = (token, float(expiry))
        return self._sas[0]

    @staticmethod
    def _entry(m: MachineTelemetry, traceparent: str | None) -> dict[str, Any]:
        props = {
            "ce_specversion": "1.0",
            "ce_type": MachineTelemetry.TYPE,
            "ce_id": str(m.event_id),
            "ce_source": "/factorypulse/simulator",
            "orgid": str(m.org_id),
            "ingress_path": "device",
            **({"traceparent": traceparent} if traceparent else {}),
        }
        return {
            "body": base64.b64encode(m.model_dump_json().encode()).decode(),
            "base64Encoded": True,
            "properties": props,
        }

    async def send(self, messages: list[MachineTelemetry]) -> None:
        for i in range(0, len(messages), self.BATCH):
            chunk = messages[i : i + self.BATCH]
            with telemetry.span(
                f"send {self.hostname}",
                parent=False,
                kind=SpanKind.PRODUCER,
                attributes={"messaging.system": "iothub", "messaging.batch.message_count": len(chunk)},
            ):
                tp = telemetry.current_traceparent()
                r = await self.client.post(
                    f"/devices/{self.device_id}/messages/events",
                    params={"api-version": self.DEVICE_API},
                    headers={
                        "Authorization": await self._sas_token(),
                        "Content-Type": "application/vnd.microsoft.iothub.json",
                    },
                    json=[self._entry(m, tp) for m in chunk],
                )
                r.raise_for_status()
            self.sent += len(chunk)

    async def close(self) -> None:
        await self.client.aclose()
