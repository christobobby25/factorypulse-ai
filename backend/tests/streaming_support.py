"""Helpers that drive the real processor → persistence → correlator path against the test database."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.inprocess import simulate

__all__ = ["CLEAN_SQL", "run", "seeded_fleet", "simulate"]

CLEAN_SQL = (
    # DELETE, not TRUNCATE ... CASCADE: a cascade from incidents follows approval_requests' foreign keys into
    # purchase_orders and inventory_movements and would wipe the seeded operations data (M5). Only the rows
    # that executed approvals created there are removed.
    "DELETE FROM purchase_order_lines l USING purchase_orders p "
    "WHERE p.id = l.purchase_order_id AND p.approval_request_id IS NOT NULL",
    "DELETE FROM purchase_orders WHERE approval_request_id IS NOT NULL",
    "DELETE FROM inventory_movements WHERE approval_request_id IS NOT NULL",
    "TRUNCATE approval_decisions",  # immutable rows: a DELETE trigger refuses; nothing references them
    "DELETE FROM machine_shutdowns",
    "DELETE FROM maintenance_work_orders",
    "DELETE FROM approval_requests",
    "DELETE FROM agent_steps",
    "DELETE FROM agent_runs",
    "UPDATE machine_anomalies SET incident_id = NULL",
    "DELETE FROM incidents",
    "TRUNCATE machine_anomalies, machine_state, ts_readings, ts_minute, ts_ingest_minute",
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
