"""``fp-worker simulator``: runs the telemetry simulator for runs requested in the web app (M8, doc 05 §2.8).

The API only inserts a ``QUEUED`` row in ``simulator_runs``. This worker (a Container Apps Job in Azure, a compose
service locally) claims it with ``simulator_claim_run``, reads the tenant's fleet under that tenant's RLS context,
and streams telemetry **in real time** through the normal transport (Event Hubs), exactly as ``fp-sim run`` does.
Every few seconds it records progress and a heartbeat, and stops when the run's status becomes ``STOPPING``.

A runner that dies leaves a stale heartbeat; the next claim marks that run FAILED instead of restarting it, because
a restart would send the same telemetry again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from factorypulse.core.config import Settings
from factorypulse.core.db import Database
from factorypulse.events.models import MachineTelemetry
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import MachineSpec, load_fleet
from factorypulse.simulator.scenarios import preset
from factorypulse.simulator.transports import EventHubTransport, Transport

log = logging.getLogger("factorypulse.simulator.runner")

POLL_S = 2.0
PROGRESS_S = 5.0
STALE_S = 60  # a run whose heartbeat is older than this is considered abandoned
INSTANCE = f"{socket.gethostname()}:{os.getpid()}"


class SimulatorRunner:
    def __init__(
        self,
        settings: Settings,
        *,
        transport_factory: Callable[[], Transport] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.db = Database(settings.model_copy(update={"database_url": settings.worker_database_url}))
        self.transport_factory = transport_factory or (lambda: EventHubTransport(settings))
        self.clock = clock

    async def close(self) -> None:
        await self.db.dispose()

    async def run(self, stop: asyncio.Event) -> None:
        log.info("simulator runner started", extra={"instance": INSTANCE})
        try:
            while not stop.is_set():
                if not await self.run_one(stop):
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), POLL_S)
        finally:
            await self.close()

    async def claim(self) -> tuple[uuid.UUID, uuid.UUID] | None:
        async with self.db.transaction(org_id=None, actor_type="SYSTEM") as session:
            row = (
                await session.execute(
                    text("SELECT * FROM simulator_claim_run(:runner, :stale)"), {"runner": INSTANCE, "stale": STALE_S}
                )
            ).first()
        return (row.run_id, row.organization_id) if row else None

    async def run_one(self, stop: asyncio.Event | None = None) -> bool:
        claimed = await self.claim()
        if claimed is None:
            return False
        run_id, org_id = claimed
        try:
            await self.execute(run_id, org_id, stop or asyncio.Event())
        except Exception as exc:
            log.exception("simulator run failed", extra={"run_id": str(run_id)})
            await self._finish(org_id, run_id, "FAILED", f"{type(exc).__name__}: {exc}"[:500])
        return True

    # ------------------------------------------------------------------ execution

    async def _load(self, org_id: uuid.UUID, run_id: uuid.UUID) -> tuple[dict[str, Any], list[MachineSpec]]:
        async with self.db.transaction(org_id=org_id, actor_type="SYSTEM") as session:
            run = (
                (
                    await session.execute(
                        text("""SELECT r.scenario, r.seed, r.duration_s, r.line_limit, f.code AS factory_code
                                FROM simulator_runs r LEFT JOIN factories f ON f.id = r.factory_id
                                WHERE r.id = :id"""),
                        {"id": run_id},
                    )
                )
                .mappings()
                .one()
            )
            # Under the tenant's RLS context the loader can only see this organization's machines.
            fleet = await session.run_sync(
                lambda s: load_fleet(s.connection(), factory_code=run["factory_code"], line_limit=run["line_limit"])
            )
        return dict(run), fleet

    async def execute(self, run_id: uuid.UUID, org_id: uuid.UUID, stop: asyncio.Event) -> None:
        run, fleet = await self._load(org_id, run_id)
        if not fleet:
            await self._finish(org_id, run_id, "FAILED", "no machines in the selected scope")
            return
        start = datetime.now(UTC).replace(microsecond=0)
        sim = Simulator(fleet, seed=run["seed"], start=start, injections=preset(run["scenario"], fleet, run["seed"]))
        await self._progress(org_id, run_id, machines=len(fleet), sent=0, simulated=0)
        log.info(
            "simulator run started",
            extra={"run_id": str(run_id), "scenario": run["scenario"], "machines": len(fleet)},
        )
        transport = self.transport_factory()
        sent, simulated = 0, 0
        wall_start = last_report = self.clock()
        buffer: list[MachineTelemetry] = []
        outcome, reason = "COMPLETED", None
        try:
            for tick in sim.ticks(run["duration_s"]):
                due = (tick.ts - start).total_seconds()
                delay = due - (self.clock() - wall_start)
                if delay > 0:
                    if buffer:  # flush at least once per simulated second, like a gateway
                        await transport.send(buffer)
                        sent, buffer = sent + len(buffer), []
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), delay)
                if stop.is_set():
                    outcome, reason = "STOPPED", "the runner shut down"
                    break
                buffer.extend(tick.messages)
                simulated = int(due) + 1
                if self.clock() - last_report >= PROGRESS_S:
                    last_report = self.clock()
                    if buffer:  # report what was actually sent
                        await transport.send(buffer)
                        sent, buffer = sent + len(buffer), []
                    if await self._progress(org_id, run_id, sent=sent, simulated=simulated) == "STOPPING":
                        outcome = "STOPPED"
                        break
            if buffer:
                await transport.send(buffer)
                sent += len(buffer)
        finally:
            await transport.close()
        await self._progress(org_id, run_id, sent=sent, simulated=simulated)
        await self._finish(org_id, run_id, outcome, reason)
        log.info("simulator run finished", extra={"run_id": str(run_id), "outcome": outcome, "sent": sent})

    async def _progress(
        self, org_id: uuid.UUID, run_id: uuid.UUID, *, sent: int, simulated: int, machines: int | None = None
    ) -> str:
        """Record progress and a heartbeat; returns the run's current status (``STOPPING`` asks us to stop)."""
        async with self.db.transaction(org_id=org_id, actor_type="SYSTEM") as session:
            status = await session.scalar(
                text("""UPDATE simulator_runs SET messages_sent = :sent, simulated_s = :sim, heartbeat_at = now(),
                               machines = coalesce(:machines, machines)
                        WHERE id = :id RETURNING status"""),
                {"sent": sent, "sim": simulated, "machines": machines, "id": run_id},
            )
        return str(status)

    async def _finish(self, org_id: uuid.UUID, run_id: uuid.UUID, status: str, error: str | None) -> None:
        async with self.db.transaction(org_id=org_id, actor_type="SYSTEM") as session:
            await session.execute(
                text("""UPDATE simulator_runs SET status = :status, error = :error, finished_at = now(),
                               heartbeat_at = now()
                        WHERE id = :id AND status IN ('RUNNING','STOPPING')"""),
                {"status": status, "error": error, "id": run_id},
            )
