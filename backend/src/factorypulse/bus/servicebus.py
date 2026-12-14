"""Azure Service Bus implementation of the event bus (tier C, ``FP_EVENT_BUS=servicebus``).

The transactional outbox stays in Postgres: ``publish`` writes one ``bus_messages`` row per destination
(``queue = 'sb:<topic or queue>'``) in the caller's transaction, so a message exists iff the business change
committed. Then:

* **Relay** (``OutboxRelay``): forwards pending rows to Service Bus in ``seq`` order and marks them DONE. Each
  service relays only the destinations it holds the *Azure Service Bus Data Sender* role on
  (``FP_SERVICEBUS_RELAY_DESTINATIONS``, derived by Terraform from the same role matrix), so least privilege holds;
  the API never reads envelopes, and its destinations are relayed by the executor. A transaction-scoped advisory
  lock per destination keeps one relay per destination at a time, which preserves per-key order.
* **Consumers** (``ServiceBusConsumer``): session receivers (per-key FIFO, like the Postgres bus). Each message's
  handler runs in a database transaction that also records ``(consumer, message id)`` in ``processed_messages``,
  so at-least-once delivery becomes exactly-once processing. Poison messages are dead-lettered at once; other
  failures are abandoned (redelivered) until the last delivery, when the ``on_dead`` hook runs, as on Postgres.

The message id is the CloudEvent id (Service Bus duplicate detection), the session id is the ordering key, the
body is the structured CloudEvent and ``traceparent`` / ``Diagnostic-Id`` carry the trace context.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from opentelemetry.trace import SpanKind
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.bus.postgres import ConsumerStats, DeadLetterHook, Handler, PoisonMessageError
from factorypulse.core import telemetry
from factorypulse.core.config import Settings
from factorypulse.core.db import set_tenant_context
from factorypulse.events.models import CloudEvent

log = logging.getLogger(__name__)
PREFIX = "sb:"

# Postgres queue name -> Service Bus entity: ("queue", name) or ("subscription", topic, subscription).
ENTITIES: dict[str, tuple[str, ...]] = {
    "correlator": ("subscription", "anomalies", "correlator"),
    "business-rules": ("subscription", "business-events", "business-rules"),
    "agent-tasks": ("queue", "agent-tasks"),
    "action-execution": ("queue", "action-execution"),
    # Subscriptions on incidents, approval-events and action-events auto-forward here (infra servicebus module).
    "notifications": ("queue", "notifications"),
}

Outcome = Literal["complete", "duplicate", "abandon", "dead_letter"]
Sender = Callable[[str, Sequence[dict[str, Any]]], Awaitable[None]]


def outbox_queue(destination: str) -> str:
    return f"{PREFIX}{destination}"


def to_message_fields(row: dict[str, Any]) -> dict[str, Any]:
    """ServiceBusMessage keyword arguments for one outbox row (kept SDK-free for tests)."""
    envelope = row["envelope"]
    props: dict[str, str] = {"cloudEvents:type": envelope["type"], "cloudEvents:source": envelope["source"]}
    if envelope.get("traceparent"):
        props["traceparent"] = envelope["traceparent"]
        props["Diagnostic-Id"] = envelope["traceparent"]  # what Azure SDK tracing and App Insights read
    return {
        "body": json.dumps(envelope),
        "message_id": str(envelope["id"]),
        "session_id": row["message_key"],
        "subject": envelope["type"],
        "content_type": "application/cloudevents+json",
        "application_properties": props,
    }


# ---------------------------------------------------------------- relay


class OutboxRelay:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        destinations: Sequence[str],
        send: Sender,
        *,
        batch_size: int = 100,
        idle_sleep_s: float = 0.2,
        max_backoff_s: float = 30.0,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.destinations = list(destinations)
        self.send = send
        self.batch_size = batch_size
        self.idle_sleep_s = idle_sleep_s
        self.max_backoff_s = max_backoff_s
        self.relayed = 0

    async def relay_destination(self, destination: str) -> int:
        """Forward one batch for ``destination``. Returns the number relayed (0 when idle or locked elsewhere)."""
        async with self.sessionmaker() as session, session.begin():
            locked = (
                await session.execute(
                    text("SELECT pg_try_advisory_xact_lock(hashtext(:k))"), {"k": f"fp-relay:{destination}"}
                )
            ).scalar()
            if not locked:
                return 0
            rows = (
                (
                    await session.execute(
                        text("""
                        SELECT seq, message_key, envelope, attempts FROM bus_messages
                        WHERE queue = :q AND status = 'PENDING' AND available_at <= now()
                        ORDER BY seq LIMIT :n
                    """),
                        {"q": outbox_queue(destination), "n": self.batch_size},
                    )
                )
                .mappings()
                .all()
            )
            if not rows:
                return 0
            try:
                with telemetry.span(
                    f"relay {destination}",
                    kind=SpanKind.PRODUCER,
                    attributes={
                        "messaging.system": "servicebus",
                        "messaging.destination.name": destination,
                        "messaging.batch.message_count": len(rows),
                    },
                ):
                    await self.send(destination, [dict(r) for r in rows])
            except Exception as exc:
                delay = min(self.max_backoff_s, 2 ** min(rows[0]["attempts"], 10))
                await session.execute(
                    text("""UPDATE bus_messages SET attempts = attempts + 1, last_error = :e,
                                available_at = now() + make_interval(secs => :d) WHERE seq = ANY(:s)"""),
                    {"e": f"{type(exc).__name__}: {exc}"[:2000], "d": delay, "s": [r["seq"] for r in rows]},
                )
                log.warning("outbox relay failed", extra={"destination": destination, "error": str(exc)[:300]})
                return 0
            await session.execute(
                text("UPDATE bus_messages SET status = 'DONE', completed_at = now() WHERE seq = ANY(:s)"),
                {"s": [r["seq"] for r in rows]},
            )
        self.relayed += len(rows)
        return len(rows)

    async def relay_once(self) -> int:
        n = 0
        for d in self.destinations:
            n += await self.relay_destination(d)
        return n

    async def run(self, stop: asyncio.Event) -> None:
        log.info("outbox relay started", extra={"destinations": self.destinations})
        while not stop.is_set():
            try:
                busy = await self.relay_once()
            except Exception:
                log.exception("outbox relay loop error")
                busy = 0
            if not busy:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.idle_sleep_s)


def servicebus_sender(settings: Settings) -> tuple[Sender, Callable[[], Awaitable[None]]]:
    """A Sender backed by the Service Bus SDK, plus its close function."""
    from azure.servicebus import ServiceBusMessage
    from azure.servicebus.aio import ServiceBusClient

    from factorypulse.core.azure import async_credential

    assert settings.servicebus_namespace
    client = ServiceBusClient(settings.servicebus_namespace, credential=async_credential())
    senders: dict[str, Any] = {}

    async def send(destination: str, rows: Sequence[dict[str, Any]]) -> None:
        sender = senders.get(destination)
        if sender is None:
            # Topics and queues share one namespace of names; the topic sender works for either kind of
            # entity in the AMQP address, but the SDK distinguishes them, so pick by what the bus declares.
            from factorypulse.bus.postgres import TOPICS

            sender = (
                client.get_topic_sender(destination) if destination in TOPICS else client.get_queue_sender(destination)
            )
            senders[destination] = sender
        await sender.send_messages([ServiceBusMessage(**to_message_fields(r)) for r in rows])

    async def close() -> None:
        for s in senders.values():
            await s.close()
        await client.close()

    return send, close


# ---------------------------------------------------------------- consumer


@dataclass
class ServiceBusConsumer:
    settings: Settings
    sessionmaker: async_sessionmaker[AsyncSession]
    queue: str
    handler: Handler
    on_dead: DeadLetterHook | None = None
    concurrency: int = 4

    def __post_init__(self) -> None:
        if self.queue not in ENTITIES:
            raise ValueError(f"no Service Bus entity for queue {self.queue!r}")
        self.stats = ConsumerStats()

    async def process(self, body: str, message_id: str, delivery_count: int) -> tuple[Outcome, str | None]:
        """Handle one message body exactly once. ``delivery_count`` counts earlier deliveries (0 on the first)."""
        try:
            event = CloudEvent.model_validate_json(body)
        except ValidationError as exc:
            return "dead_letter", f"ValidationError: {exc}"[:2000]
        try:
            async with self.sessionmaker() as session, session.begin():
                fresh = (
                    await session.execute(
                        text("""INSERT INTO processed_messages (consumer, message_id) VALUES (:c, :m)
                                ON CONFLICT DO NOTHING RETURNING 1"""),
                        {"c": self.queue, "m": event.id},
                    )
                ).first()
                if fresh is None:
                    return "duplicate", None
                with telemetry.span(
                    f"process {self.queue}",
                    parent=event.traceparent or False,
                    kind=SpanKind.CONSUMER,
                    attributes={
                        "messaging.system": "servicebus",
                        "messaging.destination.name": "/".join(ENTITIES[self.queue][1:]),
                        "messaging.message.id": message_id,
                        "messaging.message.delivery_attempt": delivery_count + 1,
                        "cloudevents.event_type": event.type,
                    },
                ) as span:
                    try:
                        await set_tenant_context(session, org_id=event.orgid, actor_type="SYSTEM")
                        await self.handler(session, event)
                    except Exception as exc:
                        telemetry.mark_error(span, f"{type(exc).__name__}: {exc}")
                        raise
                    await set_tenant_context(session, org_id=None)
            telemetry.bus_processed.add(1, {"queue": self.queue, "outcome": "done"})
            return "complete", None
        except PoisonMessageError as exc:
            error = f"PoisonMessageError: {exc}"[:2000]
            await self._dead(event, error)
            return "dead_letter", error
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:2000]
            if delivery_count + 1 >= self.settings.servicebus_max_delivery:
                await self._dead(event, error)
                return "dead_letter", error
            telemetry.bus_processed.add(1, {"queue": self.queue, "outcome": "retry"})
            log.warning("handler failed", extra={"queue": self.queue, "message_id": message_id, "error": error})
            return "abandon", error

    async def _dead(self, event: CloudEvent, error: str) -> None:
        telemetry.bus_processed.add(1, {"queue": self.queue, "outcome": "dead"})
        log.error("message dead-lettered", extra={"queue": self.queue, "message_id": str(event.id), "error": error})
        if self.on_dead is None:
            return
        try:
            async with self.sessionmaker() as session, session.begin():
                await set_tenant_context(session, org_id=event.orgid, actor_type="SYSTEM")
                await self.on_dead(session, event, error)
        except Exception:
            log.exception("dead-letter hook failed", extra={"queue": self.queue})

    async def _session_loop(self, client: Any, stop: asyncio.Event) -> None:
        from azure.servicebus import NEXT_AVAILABLE_SESSION
        from azure.servicebus.exceptions import OperationTimeoutError

        entity = ENTITIES[self.queue]
        while not stop.is_set():
            try:
                if entity[0] == "queue":
                    receiver = client.get_queue_receiver(entity[1], session_id=NEXT_AVAILABLE_SESSION, max_wait_time=5)
                else:
                    receiver = client.get_subscription_receiver(
                        entity[1], entity[2], session_id=NEXT_AVAILABLE_SESSION, max_wait_time=5
                    )
                async with receiver:
                    async for msg in receiver:
                        outcome, error = await self.process(str(msg), str(msg.message_id), msg.delivery_count or 0)
                        if outcome in ("complete", "duplicate"):
                            await receiver.complete_message(msg)
                            self.stats.processed += 1
                        elif outcome == "abandon":
                            await receiver.abandon_message(msg)
                            self.stats.retried += 1
                        else:
                            await receiver.dead_letter_message(msg, reason="processing failed", error_description=error)
                            self.stats.dead_lettered += 1
                        if stop.is_set():
                            break
            except OperationTimeoutError:
                continue  # no session with messages right now
            except Exception:
                log.exception("service bus receive error", extra={"queue": self.queue})
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=5)

    async def run(self, stop: asyncio.Event) -> None:
        from azure.servicebus.aio import ServiceBusClient

        from factorypulse.core.azure import async_credential

        assert self.settings.servicebus_namespace
        log.info("service bus consumer started", extra={"queue": self.queue, "entity": ENTITIES[self.queue]})
        async with ServiceBusClient(self.settings.servicebus_namespace, credential=async_credential()) as client:
            await asyncio.gather(*(self._session_loop(client, stop) for _ in range(self.concurrency)))
