"""Event bus: Postgres (outbox + SKIP LOCKED queues) or Azure Service Bus (outbox relayed), chosen by
``FP_EVENT_BUS``. Publishing is always ``bus.postgres.publish`` (transactional outbox); only consumption differs."""

from __future__ import annotations

import asyncio
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.bus.postgres import DeadLetterHook, Handler, PgConsumer
from factorypulse.core.config import Settings


class Consumer(Protocol):
    async def run(self, stop: asyncio.Event) -> None: ...


def make_consumer(
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    queue: str,
    handler: Handler,
    *,
    on_dead: DeadLetterHook | None = None,
) -> Consumer:
    if settings.event_bus == "servicebus":
        from factorypulse.bus.servicebus import ServiceBusConsumer

        return ServiceBusConsumer(settings, sessionmaker, queue, handler, on_dead=on_dead)
    return PgConsumer(sessionmaker, queue, handler, on_dead=on_dead)


async def run_relay(settings: Settings, sessionmaker: async_sessionmaker[AsyncSession], stop: asyncio.Event) -> None:
    """Service Bus mode: forward this service's outbox destinations until ``stop``. No-op on the Postgres bus."""
    if settings.event_bus != "servicebus" or not settings.servicebus_relay_destinations:
        return
    from factorypulse.bus.servicebus import OutboxRelay, servicebus_sender

    send, close = servicebus_sender(settings)
    try:
        await OutboxRelay(sessionmaker, settings.servicebus_relay_destinations, send).run(stop)
    finally:
        await close()
