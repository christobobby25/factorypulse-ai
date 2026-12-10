"""Service Bus event bus (tier C) against the real database, with the SDK replaced by fakes: the outbox, the relay
and exactly-once consumption are ours; Service Bus only moves the bytes. (There is no Service Bus emulator for
ARM, and CI never talks to Azure.)"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.bus import postgres as pgbus
from factorypulse.bus.postgres import PoisonMessageError, publish
from factorypulse.bus.servicebus import OutboxRelay, ServiceBusConsumer, to_message_fields
from factorypulse.core.config import Settings
from factorypulse.events.models import CloudEvent
from tests.integration.test_event_bus import _event, run_with_bus

pytestmark = pytest.mark.db
TP = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


@pytest.fixture
def sb_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    s = Settings(_env_file=None, event_bus="servicebus", servicebus_namespace="fake.servicebus.windows.net")
    monkeypatch.setattr(pgbus, "get_settings", lambda: s)
    return s


@pytest.fixture
def org_id(owner_conn: psycopg.Connection[Any], seeded: dict[str, Any]) -> uuid.UUID:
    owner_conn.execute("DELETE FROM bus_messages WHERE queue LIKE 'sb:%'")
    owner_conn.execute("DELETE FROM processed_messages WHERE consumer IN ('correlator', 'action-execution')")
    owner_conn.commit()
    row = owner_conn.execute("SELECT id FROM organizations WHERE slug = 'acme-precision'").fetchone()
    assert row
    return uuid.UUID(str(row[0]))


def test_publish_writes_one_outbox_row_per_destination(
    sb_settings: Settings, database: dict[str, str], org_id: uuid.UUID, owner_conn: psycopg.Connection[Any]
) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            assert await publish(s, "anomalies", _event(org_id, 1), key="line:1") == 1  # topic: one row, not fan-out
            assert await publish(s, "agent-tasks", _event(org_id, 2), key="incident:1") == 1

    run_with_bus(database, body)
    rows = owner_conn.execute("SELECT queue FROM bus_messages WHERE queue LIKE 'sb:%' ORDER BY seq").fetchall()
    assert [r[0] for r in rows] == ["sb:anomalies", "sb:agent-tasks"]


def test_relay_forwards_in_order_marks_done_and_backs_off_on_failure(
    sb_settings: Settings, database: dict[str, str], org_id: uuid.UUID, owner_conn: psycopg.Connection[Any]
) -> None:
    sent: list[tuple[str, list[dict[str, Any]]]] = []
    fail = {"on": True}

    async def send(destination: str, rows: Sequence[dict[str, Any]]) -> None:
        if fail["on"]:
            raise ConnectionError("namespace unreachable")
        sent.append((destination, [to_message_fields(r) for r in rows]))

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            for n in range(3):
                ev = _event(org_id, n).model_copy(update={"traceparent": TP})
                await publish(s, "action-execution", ev, key=f"approval:{n % 2}")
        relay = OutboxRelay(sm, ["action-execution"], send)
        assert await relay.relay_once() == 0  # send failed: nothing marked done
        async with sm() as s:
            attempts, pending = (
                await s.execute(
                    text(
                        "SELECT max(attempts), count(*) FILTER (WHERE status = 'PENDING') FROM bus_messages "
                        "WHERE queue = 'sb:action-execution'"
                    )
                )
            ).one()
        assert (attempts, pending) == (1, 3)
        fail["on"] = False
        async with sm() as s, s.begin():  # skip the backoff
            await s.execute(text("UPDATE bus_messages SET available_at = now() WHERE queue = 'sb:action-execution'"))
        assert await relay.relay_once() == 3
        assert await relay.relay_once() == 0

    run_with_bus(database, body)
    assert len(sent) == 1
    destination, messages = sent[0]
    assert destination == "action-execution"
    assert [json.loads(m["body"])["data"]["n"] for m in messages] == [0, 1, 2]  # outbox order
    assert [m["session_id"] for m in messages] == ["approval:0", "approval:1", "approval:0"]
    assert messages[0]["message_id"] == json.loads(messages[0]["body"])["id"]  # duplicate detection key
    assert messages[0]["application_properties"]["traceparent"] == TP
    assert messages[0]["content_type"] == "application/cloudevents+json"
    done = owner_conn.execute(
        "SELECT count(*) FROM bus_messages WHERE queue = 'sb:action-execution' AND status = 'DONE'"
    ).fetchone()
    assert done == (3,)


def test_consumer_processes_exactly_once_and_dead_letters_poison(
    sb_settings: Settings, database: dict[str, str], org_id: uuid.UUID
) -> None:
    calls: list[int] = []
    dead: list[str] = []

    async def handler(session: AsyncSession, e: CloudEvent) -> None:
        calls.append(e.data["n"])
        if e.data["n"] == 99:
            raise PoisonMessageError("cannot ever succeed")
        if e.data["n"] == 7:
            raise RuntimeError("transient")

    async def on_dead(session: AsyncSession, e: CloudEvent, error: str) -> None:
        dead.append(f"{e.data['n']}:{error.split(':')[0]}")

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        c = ServiceBusConsumer(sb_settings, sm, "action-execution", handler, on_dead=on_dead)
        ok = _event(org_id, 1).model_dump_json()
        assert (await c.process(ok, "m1", 0))[0] == "complete"
        assert (await c.process(ok, "m1", 1))[0] == "duplicate"  # redelivery after a lost completion
        assert calls == [1]

        assert (await c.process(_event(org_id, 99).model_dump_json(), "m2", 0))[0] == "dead_letter"
        assert (await c.process("{not json", "m3", 0))[0] == "dead_letter"

        flaky = _event(org_id, 7).model_dump_json()
        for delivery in range(sb_settings.servicebus_max_delivery - 1):
            assert (await c.process(flaky, "m4", delivery))[0] == "abandon"  # rolled back: retried later
        outcome, error = await c.process(flaky, "m4", sb_settings.servicebus_max_delivery - 1)
        assert outcome == "dead_letter" and error and "transient" in error

    run_with_bus(database, body)
    assert dead == ["99:PoisonMessageError", "7:RuntimeError"]
