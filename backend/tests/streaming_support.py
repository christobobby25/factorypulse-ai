"""Helpers that drive the real processor → persistence → correlator path against the test database."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.inprocess import simulate

__all__ = ["CLEAN_SQL", "run", "seeded_fleet", "simulate"]

CLEAN_SQL = (
    "UPDATE machine_anomalies SET incident_id = NULL",
    "TRUNCATE incidents, machine_anomalies, machine_state, ts_readings, ts_minute CASCADE",
    "DELETE FROM bus_messages",
)


def run(worker_url: str, body: Callable[[async_sessionmaker[AsyncSession]], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = create_async_engine(worker_url)
        try:
            await body(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(main())


def seeded_fleet(owner_url: str, org_slug: str = "acme-precision") -> list[MachineSpec]:
    """The seeded fleet only: other test modules add factories (codes ``INT*``) to the shared database."""
    from sqlalchemy import create_engine

    from factorypulse.simulator.fleet import load_fleet

    engine = create_engine(owner_url)
    with engine.connect() as conn:
        fleet = load_fleet(conn, org_slug=org_slug)
    engine.dispose()
    return [m for m in fleet if not m.factory_code.startswith("INT")]
