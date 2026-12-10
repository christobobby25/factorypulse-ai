"""Helpers for agent / approval tests: create real incidents through the streaming path, run the workers."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.actions.executor import QUEUE as EXEC_QUEUE
from factorypulse.actions.executor import expire_approvals, handle_execute, on_dead
from factorypulse.agents.llm import ChatModel
from factorypulse.agents.runner import AgentRunner
from factorypulse.bus.postgres import PgConsumer
from factorypulse.core.config import Settings
from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.scenarios import Injection, Kind
from factorypulse.stream.runner import worker_sessionmaker
from tests.streaming_support import CLEAN_SQL, run, seeded_fleet, simulate

CLEAN_M3 = (
    *CLEAN_SQL,
    "TRUNCATE api_idempotency",
    # Keep the seeded purchase/production order counters, or new numbers would collide with seeded ones.
    "DELETE FROM org_counters WHERE name NOT IN ('purchase_order', 'production_order')",
)


def libpq(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def owner_exec(database: dict[str, str], sql: str, params: Any = None) -> list[Any]:
    with psycopg.connect(libpq(database["owner"])) as conn:
        cur = conn.execute(sql, params)
        rows = cur.fetchall() if cur.description else []
        conn.commit()
    return rows


def clean(database: dict[str, str]) -> None:
    with psycopg.connect(libpq(database["owner"])) as conn:
        for sql in CLEAN_M3:
            conn.execute(sql)
        conn.execute("UPDATE organizations SET settings = settings - 'agent_budgets_override'")


def line_fleet(database: dict[str, str], line_id: str | uuid.UUID) -> list[MachineSpec]:
    return [m for m in seeded_fleet(database["owner"]) if str(m.info.line_id) == str(line_id)]


def make_incident(
    database: dict[str, str],
    fleet: list[MachineSpec],
    machine: MachineSpec,
    kind: Kind = Kind.OVERHEATING,
    *,
    onset_s: int = 450,
    duration_s: int = 660,
) -> uuid.UUID:
    """Simulate ``fleet`` for ``duration_s`` ending now with ``kind`` on ``machine``; return the incident id."""
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=duration_s)
    injections = [Injection(kind, onset_s, duration_s, [machine.info.machine_id])]

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        await simulate(sm, fleet, injections, duration_s, start=start, correlate=True)

    run(database["worker"], body)
    rows = owner_exec(
        database,
        "SELECT id FROM incidents WHERE %s = ANY(machine_ids) ORDER BY opened_at DESC LIMIT 1",
        (machine.info.machine_id,),
    )
    assert rows, "the injected fault did not produce an incident"
    return uuid.UUID(str(rows[0][0]))


def run_agents(settings: Settings, model: ChatModel | None = None) -> int:
    async def main() -> int:
        runner = AgentRunner(settings, model=model)
        try:
            await runner.sync()
            return await runner.drain()
        finally:
            await runner.close()

    return asyncio.run(main())


def run_executor(settings: Settings) -> int:
    async def main() -> int:
        sm = worker_sessionmaker(settings)
        try:
            return await PgConsumer(sm, EXEC_QUEUE, handle_execute, on_dead=on_dead, base_backoff_s=0).drain()
        finally:
            await sm.kw["bind"].dispose()

    return asyncio.run(main())


def run_expiry(settings: Settings) -> int:
    async def main() -> int:
        sm = worker_sessionmaker(settings)
        try:
            return await expire_approvals(sm)
        finally:
            await sm.kw["bind"].dispose()

    return asyncio.run(main())


def decide(
    client: Any, headers: dict[str, str], approval_id: Any, decision: str = "APPROVE", comment: str | None = None
) -> Any:
    current = client.get(f"/api/v1/approvals/{approval_id}", headers=headers)
    etag = current.headers.get("ETag", '"1"')
    return client.post(
        f"/api/v1/approvals/{approval_id}/decision",
        headers={**headers, "If-Match": etag, "Idempotency-Key": str(uuid.uuid4())},
        json={"decision": decision, "comment": comment},
    )


__all__ = ["Kind", "MachineSpec"]
