"""Postgres event bus: Service Bus semantics (dedup, per-key FIFO, retry, DLQ, poison, fan-out)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from factorypulse.bus.postgres import PgConsumer, PoisonMessageError, publish
from factorypulse.events.models import CloudEvent

pytestmark = pytest.mark.db
QUEUE = "action-execution"


@pytest.fixture
def org_id(owner_conn: psycopg.Connection[Any], seeded: dict[str, Any]) -> uuid.UUID:
    owner_conn.execute("DELETE FROM bus_messages WHERE queue IN ('action-execution', 'correlator')")
    owner_conn.commit()
    row = owner_conn.execute("SELECT id FROM organizations WHERE slug = 'acme-precision'").fetchone()
    assert row
    return uuid.UUID(str(row[0]))


def _event(
    org: uuid.UUID, n: int, *, id: uuid.UUID | None = None, type: str = "com.factorypulse.test.v1"
) -> CloudEvent:
    return CloudEvent(id=id or uuid.uuid4(), type=type, source="/tests", orgid=org, data={"n": n})


def run_with_bus(database: dict[str, str], body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = create_async_engine(database["worker"])
        try:
            await body(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(main())


def test_duplicate_detection(database: dict[str, str], org_id: uuid.UUID) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        ev = _event(org_id, 1)
        async with sm() as s, s.begin():
            assert await publish(s, QUEUE, ev, key="k") == 1
            assert await publish(s, QUEUE, ev, key="k") == 0
        seen: list[int] = []

        async def handler(_: AsyncSession, e: CloudEvent) -> None:
            seen.append(e.data["n"])

        assert await PgConsumer(sm, QUEUE, handler).drain() == 1
        assert seen == [1]

    run_with_bus(database, body)


def test_outbox_publish_rolls_back_with_the_transaction(database: dict[str, str], org_id: uuid.UUID) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            await publish(s, QUEUE, _event(org_id, 1), key="k")
            await s.rollback()

        async def handler(_: AsyncSession, __: CloudEvent) -> None:
            raise AssertionError("nothing should be delivered")

        assert await PgConsumer(sm, QUEUE, handler).drain() == 0

    run_with_bus(database, body)


def test_per_key_fifo_and_head_of_line_blocking(database: dict[str, str], org_id: uuid.UUID) -> None:
    """A failing head message blocks its own key (session) but not other keys."""

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            for n in range(3):
                await publish(s, QUEUE, _event(org_id, n), key="a")
            for n in range(10, 13):
                await publish(s, QUEUE, _event(org_id, n), key="b")
        seen: list[int] = []

        async def handler(_: AsyncSession, e: CloudEvent) -> None:
            if e.data["n"] == 0:
                raise RuntimeError("transient")
            seen.append(e.data["n"])

        consumer = PgConsumer(sm, QUEUE, handler, base_backoff_s=3600)
        await consumer.drain()
        assert seen == [10, 11, 12]  # key "a" is stuck behind its backing-off head
        assert consumer.stats.retried == 1

    run_with_bus(database, body)


def test_retries_then_dead_letters(
    database: dict[str, str], org_id: uuid.UUID, owner_conn: psycopg.Connection[Any]
) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            await publish(s, QUEUE, _event(org_id, 1), key="k", max_attempts=3)
        attempts = 0

        async def handler(session: AsyncSession, _: CloudEvent) -> None:
            nonlocal attempts
            attempts += 1
            raise RuntimeError("downstream unavailable")

        consumer = PgConsumer(sm, QUEUE, handler, base_backoff_s=0)
        await consumer.drain()
        assert attempts == 3
        assert (consumer.stats.retried, consumer.stats.dead_lettered) == (2, 1)

    run_with_bus(database, body)
    row = owner_conn.execute(
        f"SELECT status, attempts, last_error FROM bus_messages WHERE queue = '{QUEUE}'"
    ).fetchone()
    assert row[0] == "DEAD" and row[1] == 3 and "downstream unavailable" in row[2]


def test_handler_effects_roll_back_on_failure(
    database: dict[str, str], org_id: uuid.UUID, owner_conn: psycopg.Connection[Any]
) -> None:
    marker = f"bus-test-{uuid.uuid4()}"

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            await publish(s, QUEUE, _event(org_id, 1), key="k", max_attempts=1)

        async def handler(session: AsyncSession, e: CloudEvent) -> None:
            from sqlalchemy import text

            await session.execute(
                text(
                    "INSERT INTO audit_events (organization_id, actor_type, action, resource_type, outcome) "
                    "VALUES (:org, 'SYSTEM', :action, 'test', 'SUCCESS')"
                ),
                {"org": e.orgid, "action": marker},
            )
            raise RuntimeError("after the side effect")

        await PgConsumer(sm, QUEUE, handler).drain()

    run_with_bus(database, body)
    assert owner_conn.execute("SELECT count(*) FROM audit_events WHERE action = %s", (marker,)).fetchone() == (0,)


def test_poison_messages_skip_retries(database: dict[str, str], org_id: uuid.UUID) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            await publish(s, QUEUE, _event(org_id, 1), key="k", max_attempts=5)
        calls = 0

        async def handler(_: AsyncSession, __: CloudEvent) -> None:
            nonlocal calls
            calls += 1
            raise PoisonMessageError("cannot ever succeed")

        consumer = PgConsumer(sm, QUEUE, handler)
        await consumer.drain()
        assert calls == 1
        assert consumer.stats.dead_lettered == 1

    run_with_bus(database, body)


def test_topic_fans_out_to_subscriptions(database: dict[str, str], org_id: uuid.UUID) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            assert await publish(s, "anomalies", _event(org_id, 1), key="line:x") == 1  # → correlator
            with pytest.raises(ValueError, match="unknown topic"):
                await publish(s, "nope", _event(org_id, 2), key="x")

    run_with_bus(database, body)


def test_handler_runs_in_the_event_tenant(database: dict[str, str], org_id: uuid.UUID) -> None:
    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        async with sm() as s, s.begin():
            await publish(s, QUEUE, _event(org_id, 1), key="k")
        seen: list[Any] = []

        async def handler(session: AsyncSession, _: CloudEvent) -> None:
            from sqlalchemy import text

            seen.append((await session.execute(text("SELECT current_setting('app.org_id')"))).scalar_one())
            seen.append(
                (await session.execute(text("SELECT count(DISTINCT organization_id) FROM machines"))).scalar_one()
            )

        await PgConsumer(sm, QUEUE, handler).drain()
        assert seen == [str(org_id), 1]

    run_with_bus(database, body)
