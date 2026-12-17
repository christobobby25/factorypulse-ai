"""Gateway batching (M10): several machine messages per Event Hubs event, read back unchanged by the consumers."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest
from azure.eventhub import EventData

from factorypulse.core.config import Settings
from factorypulse.events.models import MachineRunState, MachineTelemetry, Reading, ReadingQuality
from factorypulse.simulator import transports
from factorypulse.stream.runner import _parse


def _msg(i: int) -> MachineTelemetry:
    machine = uuid.UUID(int=i * 7 + 1)
    return MachineTelemetry(
        event_id=uuid.uuid5(machine, str(i)),
        org_id=uuid.UUID(int=99),
        factory_id=uuid.UUID(int=98),
        line_id=uuid.UUID(int=97),
        machine_id=machine,
        seq=1000 + i,
        ts=datetime(2026, 1, 1, tzinfo=UTC),
        state=MachineRunState.RUNNING,
        operating_hours=1.0,
        production_count=i,
        readings=[
            Reading(
                sensor_id=uuid.uuid5(machine, "t"),
                type="TEMPERATURE",
                value=60.0 + i,
                unit="degC",
                quality=ReadingQuality.GOOD,
            )
        ],
    )


class FakeBatch(list[EventData]):
    def add(self, event: EventData) -> None:
        self.append(event)


class FakeProducer:
    def __init__(self) -> None:
        self.sent: dict[str, list[EventData]] = {}

    async def get_partition_ids(self) -> list[str]:
        return ["0", "1"]

    async def create_batch(self, partition_id: str) -> FakeBatch:
        batch = FakeBatch()
        batch.partition = partition_id  # type: ignore[attr-defined]
        return batch

    async def send_batch(self, batch: FakeBatch) -> None:
        self.sent.setdefault(batch.partition, []).extend(batch)  # type: ignore[attr-defined]

    async def close(self) -> None:
        return None


def _send(monkeypatch: pytest.MonkeyPatch, per_event: int, messages: list[MachineTelemetry]) -> FakeProducer:
    producer = FakeProducer()
    monkeypatch.setattr(transports.clients, "producer", lambda _settings: producer)
    t = transports.EventHubTransport(Settings(), max_events_per_s=0, per_event=per_event)
    asyncio.run(t.send(messages))
    return producer


def test_batched_events_carry_whole_partitions_and_parse_back(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [_msg(i) for i in range(23)]
    producer = _send(monkeypatch, 10, messages)

    events = [e for group in producer.sent.values() for e in group]
    assert len(events) < len(messages)
    for pid, group in producer.sent.items():
        for e in group:
            body = json.loads(e.body_as_str())
            members = body if isinstance(body, list) else [body]  # a lone remainder is sent as a plain message
            # each machine keeps its partition, so per-machine order survives batching
            assert {uuid.UUID(m["machine_id"]).int % 2 for m in members} == {int(pid)}
            assert e.properties.get("fp_batch", 1) == len(members) <= 10
    stats = {"invalid": 0}
    parsed = sorted((m for m, _, _ in _parse(events, stats)), key=lambda m: m.seq)
    assert parsed == messages
    assert stats["invalid"] == 0


def test_batch_ids_are_deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [_msg(i) for i in range(6)]
    first = _send(monkeypatch, 3, messages)
    second = _send(monkeypatch, 3, messages)
    ids = [[e.properties["ce_id"] for e in first.sent[p]] for p in sorted(first.sent)]
    assert ids == [[e.properties["ce_id"] for e in second.sent[p]] for p in sorted(second.sent)]


def test_single_messages_are_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [_msg(i) for i in range(4)]
    producer = _send(monkeypatch, 1, messages)
    events = [e for group in producer.sent.values() for e in group]
    assert len(events) == 4
    assert all("fp_batch" not in e.properties for e in events)
    assert {e.properties["ce_id"] for e in events} == {str(m.event_id) for m in messages}


def test_a_malformed_batch_is_counted_and_skipped() -> None:
    stats = {"invalid": 0}
    assert _parse([EventData('[{"not": "telemetry"}]')], stats) == []
    assert stats["invalid"] == 1
