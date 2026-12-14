"""Postgres-backed event bus: the zero-cost stand-in for Azure Service Bus (ADR-0007).

Semantics mirror the Service Bus features the design relies on:

* **Topics → subscriptions:** publishing to a topic writes one row per subscribed queue.
* **Duplicate detection:** ``UNIQUE (queue, id)``; the CloudEvent id is the MessageId.
* **Sessions:** per ``message_key`` FIFO. A consumer only claims the *oldest* pending message of a key, so a
  locked or backing-off head message blocks its successors.
* **Retries + dead-lettering:** exponential backoff; after ``max_attempts`` (or on a poison message) → DEAD.
* **Transactional outbox:** ``publish`` writes in the caller's transaction, so a message exists iff the
  business change committed.
* **Trace propagation:** ``publish`` stamps the CloudEvent ``traceparent`` with a producer span; the consumer
  continues that trace in a consumer span around the handler, so a chain of handlers forms one trace.

Handlers run inside the same transaction that claims and completes the message, so their database effects
happen exactly once per message.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from opentelemetry.trace import SpanKind
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.core import telemetry
from factorypulse.core.config import get_settings
from factorypulse.core.db import set_tenant_context
from factorypulse.events.models import CloudEvent

log = logging.getLogger(__name__)

# Topic → subscription queues. Queues not listed here are addressed directly.
TOPICS: dict[str, tuple[str, ...]] = {
    "anomalies": ("correlator",),
    # The live UI reads the database (SSE). In-app notifications subscribe to these three (M9).
    "incidents": ("notifications",),
    "approval-events": ("notifications",),
    "agent-events": (),
    "action-events": ("notifications",),
    "business-events": ("business-rules",),  # inspections, supplier status, stock levels (M5)
}
QUEUES = {"correlator", "business-rules", "agent-tasks", "action-execution", "notifications"}


class PoisonMessageError(Exception):
    """Raise from a handler for messages that can never succeed: they are dead-lettered immediately."""


async def publish(
    session: AsyncSession, destination: str, event: CloudEvent, *, key: str, max_attempts: int = 5
) -> int:
    """Publish within the caller's transaction. Returns the number of queue rows written (0 = duplicate)."""
    if destination not in TOPICS and destination not in QUEUES:
        raise ValueError(f"unknown topic or queue {destination!r}")
    if get_settings().event_bus == "servicebus":
        # One outbox row per destination; the relay forwards it and Service Bus fans topics out.
        queues: tuple[str, ...] = (f"sb:{destination}",)
    else:
        queues = TOPICS.get(destination, (destination,))
    with telemetry.span(
        f"publish {destination}",
        kind=SpanKind.PRODUCER,
        attributes=_span_attributes(destination, event, key),
    ):
        if event.traceparent is None:
            event = event.model_copy(update={"traceparent": telemetry.current_traceparent()})
        return await _insert(session, queues, event, key, max_attempts)


def _span_attributes(destination: str, event: CloudEvent, key: str | None = None) -> dict[str, str]:
    attrs = {
        "messaging.system": "factorypulse.pgbus",
        "messaging.destination.name": destination,
        "messaging.message.id": str(event.id),
        "cloudevents.event_type": event.type,
        "factorypulse.org_id": str(event.orgid),
    }
    if key:
        attrs["messaging.message.conversation_id"] = key  # the ordering (session) key
    return attrs


async def _insert(
    session: AsyncSession, queues: tuple[str, ...], event: CloudEvent, key: str, max_attempts: int
) -> int:
    written = 0
    for queue in queues:
        result = await session.execute(
            text("""
                INSERT INTO bus_messages (id, queue, message_key, type, organization_id, envelope, max_attempts)
                VALUES (:id, :queue, :key, :type, :org, CAST(:envelope AS jsonb), :max_attempts)
                ON CONFLICT (queue, id) DO NOTHING
            """),
            {
                "id": event.id,
                "queue": queue,
                "key": key,
                "type": event.type,
                "org": event.orgid,
                "envelope": event.model_dump_json(),
                "max_attempts": max_attempts,
            },
        )
        written += getattr(result, "rowcount", 0) or 0
    return written


Handler = Callable[[AsyncSession, CloudEvent], Awaitable[None]]
DeadLetterHook = Callable[[AsyncSession, CloudEvent, str], Awaitable[None]]

_CLAIM = text("""
    SELECT seq, envelope, attempts, max_attempts FROM bus_messages m
    WHERE m.queue = :queue AND m.status = 'PENDING' AND m.available_at <= now()
      AND NOT EXISTS (
        SELECT 1 FROM bus_messages p
        WHERE p.queue = m.queue AND p.message_key = m.message_key AND p.status = 'PENDING' AND p.seq < m.seq)
    ORDER BY m.seq
    LIMIT 1
    FOR UPDATE SKIP LOCKED
""")


@dataclass
class ConsumerStats:
    processed: int = 0
    retried: int = 0
    dead_lettered: int = 0


class PgConsumer:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        queue: str,
        handler: Handler,
        *,
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 60.0,
        idle_sleep_s: float = 0.2,
        on_dead: DeadLetterHook | None = None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.queue = queue
        self.handler = handler
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.idle_sleep_s = idle_sleep_s
        self.on_dead = on_dead
        self.stats = ConsumerStats()

    async def process_one(self) -> bool:
        """Claim, handle and settle one message. Returns False when nothing was available."""
        async with self.sessionmaker() as session, session.begin():
            row = (await session.execute(_CLAIM, {"queue": self.queue})).first()
            if row is None:
                return False
            seq, envelope, attempts, max_attempts = row
            error: str | None = None
            poison = False
            event: CloudEvent | None = None
            try:
                event = CloudEvent.model_validate(envelope)
                with telemetry.span(
                    f"process {self.queue}",
                    parent=event.traceparent or False,
                    kind=SpanKind.CONSUMER,
                    attributes={
                        **_span_attributes(self.queue, event),
                        "messaging.operation.type": "process",
                        "messaging.message.delivery_attempt": attempts + 1,
                    },
                ) as span:
                    try:
                        async with session.begin_nested():  # handler effects roll back alone on failure
                            await set_tenant_context(session, org_id=event.orgid, actor_type="SYSTEM")
                            await self.handler(session, event)
                    except Exception as exc:
                        telemetry.mark_error(span, f"{type(exc).__name__}: {exc}")
                        raise
            except (ValidationError, PoisonMessageError) as exc:
                poison, error = True, f"{type(exc).__name__}: {exc}"[:2000]
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"[:2000]
                log.warning("handler failed", extra={"queue": self.queue, "seq": seq, "error": error})
            await set_tenant_context(session, org_id=None)
            if error is None:
                await session.execute(
                    text(
                        "UPDATE bus_messages SET status='DONE', completed_at=now(), attempts=attempts+1 WHERE seq=:seq"
                    ),
                    {"seq": seq},
                )
                self.stats.processed += 1
                telemetry.bus_processed.add(1, {"queue": self.queue, "outcome": "done"})
            elif poison or attempts + 1 >= max_attempts:
                await session.execute(
                    text(
                        "UPDATE bus_messages SET status='DEAD', completed_at=now(), attempts=attempts+1, "
                        "last_error=:err WHERE seq=:seq"
                    ),
                    {"seq": seq, "err": error},
                )
                self.stats.dead_lettered += 1
                telemetry.bus_processed.add(1, {"queue": self.queue, "outcome": "dead"})
                log.error("message dead-lettered", extra={"queue": self.queue, "seq": seq, "error": error})
                if self.on_dead is not None and event is not None:
                    # Lets the owner of the message record the failure (e.g. approval → EXECUTION_FAILED).
                    try:
                        async with session.begin_nested():
                            await set_tenant_context(session, org_id=event.orgid, actor_type="SYSTEM")
                            await self.on_dead(session, event, error)
                    except Exception:
                        log.exception("dead-letter hook failed", extra={"queue": self.queue, "seq": seq})
                    await set_tenant_context(session, org_id=None)
            else:
                delay = min(self.max_backoff_s, self.base_backoff_s * 2**attempts)
                await session.execute(
                    text(
                        "UPDATE bus_messages SET attempts=attempts+1, last_error=:err, "
                        "available_at = now() + make_interval(secs => :delay) WHERE seq=:seq"
                    ),
                    {"seq": seq, "err": error, "delay": delay},
                )
                self.stats.retried += 1
                telemetry.bus_processed.add(1, {"queue": self.queue, "outcome": "retry"})
            return True

    async def drain(self, max_messages: int = 10_000) -> int:
        """Process until the queue has nothing available (tests, batch jobs)."""
        n = 0
        while n < max_messages and await self.process_one():
            n += 1
        return n

    async def run(self, stop: asyncio.Event) -> None:
        log.info("consumer started", extra={"queue": self.queue})
        last_report = time.monotonic()
        while not stop.is_set():
            try:
                busy = await self.process_one()
            except Exception:
                log.exception("consumer loop error", extra={"queue": self.queue})
                busy = False
            if not busy:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.idle_sleep_s)
            if time.monotonic() - last_report > 60:
                log.info("consumer stats", extra={"queue": self.queue, **self.stats.__dict__})
                last_report = time.monotonic()


async def dead_letters(session: AsyncSession, queue: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT seq, queue, type, attempts, last_error, created_at FROM bus_messages "
            "WHERE status='DEAD' AND (:q IS NULL OR queue=:q) ORDER BY seq DESC LIMIT :limit"
        ),
        {"q": queue, "limit": limit},
    )
    return [dict(r._mapping) for r in rows]
