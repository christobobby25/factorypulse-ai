"""Telemetry simulator control (M8, doc 05 §2.8): request, list and stop simulator runs.

The API records the request; the ``simulator`` worker runs it (``factorypulse.simulator.runner``). Rules:

* ``simulator:execute`` over the run's target: a factory, or the whole organization when no factory is given.
* One active run per organization (a partial unique index): two runs would drive the same machines at once.
* Runs are real time only. A faster-than-real-time run would stamp telemetry in the future.
* Starting and stopping are audited.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from factorypulse.authz.engine import org_path
from factorypulse.core.errors import ConflictError, NotFoundError
from factorypulse.core.ids import uuid7
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import Page, decode_cursor, encode_cursor, require
from factorypulse.domain.context import Ctx

Status = Literal["QUEUED", "RUNNING", "STOPPING", "COMPLETED", "STOPPED", "FAILED"]
ACTIVE = ("QUEUED", "RUNNING", "STOPPING")


class Scenario(BaseModel):
    key: str
    name: str
    description: str
    suggested_duration_s: int


SCENARIOS = [
    Scenario(key="healthy", name="Healthy", description="Normal operation on every machine.", suggested_duration_s=900),
    Scenario(
        key="overheating",
        name="Overheating",
        description="One machine's temperature climbs past its limit after 10 minutes, for 15 minutes.",
        suggested_duration_s=1800,
    ),
    Scenario(
        key="abnormal_vibration",
        name="Abnormal vibration",
        description="A 5-minute vibration burst on one machine after 10 minutes.",
        suggested_duration_s=1200,
    ),
    Scenario(
        key="gradual_degradation",
        name="Gradual degradation",
        description="One machine's vibration drifts upward over 90 minutes (the predictive-maintenance case).",
        suggested_duration_s=6600,
    ),
    Scenario(
        key="sudden_failure",
        name="Sudden failure",
        description="One machine faults after 10 minutes and stays down for 10 minutes.",
        suggested_duration_s=1500,
    ),
    Scenario(
        key="factory_downtime",
        name="Factory downtime",
        description="Every machine in one factory goes offline for 5 minutes after 15 minutes.",
        suggested_duration_s=1500,
    ),
    Scenario(
        key="mixed",
        name="Mixed",
        description="Six faults of every kind spread over 80 minutes, on different machines.",
        suggested_duration_s=5400,
    ),
]
SCENARIO_KEYS = {s.key for s in SCENARIOS}


class SimulatorRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: str = Field(min_length=1, max_length=40)
    factory_id: uuid.UUID | None = None
    seed: int = Field(default=42, ge=0, le=2**31 - 1)
    duration_s: int = Field(default=900, ge=60, le=86400)
    line_limit: int | None = Field(default=None, ge=1, le=100)


class SimulatorRunOut(BaseModel):
    id: uuid.UUID
    scenario: str
    factory_id: uuid.UUID | None
    factory_code: str | None
    seed: int
    duration_s: int
    line_limit: int | None
    status: Status
    requested_by: uuid.UUID | None
    requested_by_name: str | None
    stop_requested_by: uuid.UUID | None
    machines: int | None
    messages_sent: int
    simulated_s: int
    error: str | None
    queued_at: datetime
    started_at: datetime | None
    heartbeat_at: datetime | None
    finished_at: datetime | None


SELECT_RUN = """
SELECT r.id, r.scenario, r.factory_id, f.code AS factory_code, r.seed, r.duration_s, r.line_limit, r.status,
       r.requested_by, u.display_name AS requested_by_name, r.stop_requested_by, r.machines, r.messages_sent,
       r.simulated_s, r.error, r.queued_at, r.started_at, r.heartbeat_at, r.finished_at, r.scope_path::text AS path
FROM simulator_runs r
LEFT JOIN factories f ON f.id = r.factory_id
LEFT JOIN users u ON u.id = r.requested_by
"""


def _out(row: dict[str, object]) -> SimulatorRunOut:
    return SimulatorRunOut.model_validate({k: v for k, v in row.items() if k != "path"})


async def _target(ctx: Ctx, factory_id: uuid.UUID | None) -> str:
    if factory_id is None:
        return org_path(ctx.org_id)
    factory = await load_asset(ctx, KINDS["factory"], factory_id)
    return str(factory.scope_path)


async def list_scenarios(ctx: Ctx) -> list[Scenario]:
    if ctx.principal.allowed_paths("simulator:read") == []:
        await require(ctx, "simulator:read", org_path(ctx.org_id), "simulator_run", None)
    return SCENARIOS


async def list_runs(ctx: Ctx, status: str | None, cursor: str | None, limit: int) -> Page[SimulatorRunOut]:
    paths = ctx.principal.allowed_paths("simulator:read")
    if paths == []:
        return Page([], None)
    limit = max(1, min(limit, 100))
    rows = (
        (
            await ctx.session.execute(
                text(
                    SELECT_RUN
                    + """WHERE (CAST(:status AS text) IS NULL OR r.status = :status)
                         AND (CAST(:cursor AS uuid) IS NULL OR r.id < CAST(:cursor AS uuid))
                         ORDER BY r.id DESC LIMIT :limit"""
                ),
                {"status": status, "cursor": decode_cursor(cursor) if cursor else None, "limit": 4 * limit + 1},
            )
        )
        .mappings()
        .all()
    )
    # Scope: a factory-scoped reader sees the runs of their factories and the organization-wide ones.
    visible = [r for r in rows if ctx.principal.can_see("simulator:read", str(r["path"]))]
    page = [_out(dict(r)) for r in visible[:limit]]
    more = len(visible) > limit or len(rows) > 4 * limit
    return Page(page, encode_cursor(page[-1].id) if more and page else None)


async def get_run(ctx: Ctx, run_id: uuid.UUID) -> SimulatorRunOut:
    row = (await ctx.session.execute(text(SELECT_RUN + "WHERE r.id = :id"), {"id": run_id})).mappings().first()
    if row is None or not ctx.principal.can_see("simulator:read", str(row["path"])):
        raise NotFoundError("Simulator run not found")
    return _out(dict(row))


async def start_run(ctx: Ctx, data: SimulatorRunCreate) -> SimulatorRunOut:
    if data.scenario not in SCENARIO_KEYS:
        raise NotFoundError(f"Unknown scenario {data.scenario!r}")
    path = await _target(ctx, data.factory_id)
    await require(ctx, "simulator:execute", path, "simulator_run", None)
    run_id = uuid7()
    try:
        async with ctx.session.begin_nested():
            await ctx.session.execute(
                text("""INSERT INTO simulator_runs (id, organization_id, factory_id, scenario, seed, duration_s,
                                                    line_limit, requested_by, scope_path)
                        VALUES (:id, :org, :factory, :scenario, :seed, :duration, :lines, :user,
                                CAST(:path AS ltree))"""),
                {
                    "id": run_id,
                    "org": ctx.org_id,
                    "factory": data.factory_id,
                    "scenario": data.scenario,
                    "seed": data.seed,
                    "duration": data.duration_s,
                    "lines": data.line_limit,
                    "user": ctx.principal.user_id,
                    "path": path,
                },
            )
    except IntegrityError as exc:
        if "simulator_runs_one_active" in str(exc.orig):
            raise ConflictError(
                "A simulator run is already queued or running for this organization; stop it first"
            ) from exc
        raise
    await audit.record(ctx, "simulator.start", "simulator_run", run_id, details=data.model_dump(mode="json"))
    return await get_run(ctx, run_id)


async def stop_run(ctx: Ctx, run_id: uuid.UUID) -> SimulatorRunOut:
    run = (
        (
            await ctx.session.execute(
                text("SELECT status, scope_path::text AS path FROM simulator_runs WHERE id = :id FOR UPDATE"),
                {"id": run_id},
            )
        )
        .mappings()
        .first()
    )
    if run is None or not ctx.principal.can_see("simulator:read", str(run["path"])):
        raise NotFoundError("Simulator run not found")
    await require(ctx, "simulator:execute", str(run["path"]), "simulator_run", run_id)
    if run["status"] not in ACTIVE:
        raise ConflictError(f"The run has already finished ({run['status']})")
    # A queued run never started: it ends at once. A running one is stopped by its runner within seconds.
    new = "STOPPED" if run["status"] == "QUEUED" else "STOPPING"
    await ctx.session.execute(
        text("""UPDATE simulator_runs SET status = :new, stop_requested_by = :user,
                       finished_at = CASE WHEN :finished THEN now() END
                WHERE id = :id"""),
        {"new": new, "finished": new == "STOPPED", "user": ctx.principal.user_id, "id": run_id},
    )
    await audit.record(ctx, "simulator.stop", "simulator_run", run_id, details={"from": run["status"]})
    return await get_run(ctx, run_id)
