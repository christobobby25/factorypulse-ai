"""Operations read models: live machine state, telemetry series, anomalies and incidents.

Authorization (doc 03):

* Machine-level resources (state, telemetry, anomalies) are visible inside a granted scope. A machine the caller
  cannot see at all is 404; a visible machine without the needed permission is 403 (audited).
* Incidents are line- or factory-scoped. A factory-wide incident (e.g. utility outage) is visible to users scoped
  below that factory, because it affects them; changing it needs ``incident:update`` over the whole factory.
* Executives read telemetry as aggregates only (matrix note 5): bins of at least one minute.
"""

from __future__ import annotations

import base64
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Select, and_, func, or_, select

from factorypulse.core.config import get_settings
from factorypulse.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PreconditionFailedError,
    ValidationProblem,
)
from factorypulse.db.models import Incident, Machine, MachineAnomaly, MachineState
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import MAX_LIMIT, require, scope_filter
from factorypulse.domain.context import Ctx
from factorypulse.events.models import AnomalyType, Severity
from factorypulse.timeseries.store import MAX_POINTS, SeriesPoint, TimeSeriesStore, build_store

SENSOR_TYPES = ("TEMPERATURE", "VIBRATION", "PRESSURE", "RPM", "POWER")
MAX_RANGE = timedelta(days=31)
AGGREGATE_MIN_BIN_S = 60


@lru_cache
def store() -> TimeSeriesStore:
    """The configured time-series backend (FP_TIMESERIES_BACKEND): Postgres locally, ADX in tier C."""
    return build_store(get_settings())


# ------------------------------------------------------------------ schemas


class MachineStateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    machine_id: uuid.UUID
    asset_tag: str
    name: str
    line_id: uuid.UUID
    state: str
    health_score: float
    active_anomalies: int
    last_readings: dict[str, float]
    operating_hours: float | None
    production_count: int | None
    last_error_code: str | None
    observed_at: datetime


class SeriesPointOut(BaseModel):
    ts: datetime
    avg: float
    min: float
    max: float
    n: int


class MachineHealthOut(BaseModel):
    machine_id: uuid.UUID
    asset_tag: str
    name: str
    state: str | None = Field(description="Current state (live), not over the period")
    health_score: float | None = Field(description="Current health score (live)")
    messages: int = Field(description="Telemetry messages in the period")
    availability: float | None = Field(description="Share of messages in the period reporting RUNNING")
    max_temperature: float | None
    max_vibration: float | None
    anomalies: int = Field(description="Anomalies detected in the period")


class LineHealthOut(BaseModel):
    line_id: uuid.UUID
    start: datetime
    end: datetime
    availability: float | None = Field(description="Mean availability of machines that reported in the period")
    machines: list[MachineHealthOut]


class TelemetryOut(BaseModel):
    machine_id: uuid.UUID
    sensor_type: str
    start: datetime
    end: datetime
    bin_seconds: int
    points: list[SeriesPointOut]


class AnomalyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    machine_id: uuid.UUID
    line_id: uuid.UUID
    factory_id: uuid.UUID
    incident_id: uuid.UUID | None
    detector: str
    anomaly_type: str
    severity: str
    sensor_type: str | None
    window_start: datetime
    window_end: datetime
    evidence: dict[str, Any]
    status: str
    acknowledged_by: uuid.UUID | None
    acknowledged_at: datetime | None
    detected_at: datetime


class IncidentStatus(StrEnum):
    OPEN = "OPEN"
    INVESTIGATING = "INVESTIGATING"
    MITIGATING = "MITIGATING"
    RESOLVED = "RESOLVED"


class IncidentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    factory_id: uuid.UUID
    line_id: uuid.UUID | None
    title: str
    status: str
    severity: str
    category: str = Field(description="EQUIPMENT (telemetry), QUALITY, SUPPLY or PRODUCTION (business rules)")
    anomaly_types: list[str]
    machine_ids: list[uuid.UUID]
    anomaly_count: int
    opened_at: datetime
    last_anomaly_at: datetime
    resolved_at: datetime | None
    resolution_note: str | None
    updated_at: datetime
    version: int


class IncidentDetailOut(IncidentOut):
    anomalies: list[AnomalyOut]
    details: dict[str, Any] = Field(
        default_factory=dict, description="Business-rule evidence (defect mix, lot, supplier, at-risk items)"
    )


class IncidentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: IncidentStatus | None = None
    resolution_note: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def _resolution_needs_note(self) -> IncidentUpdate:
        if self.status is IncidentStatus.RESOLVED and not (self.resolution_note or "").strip():
            raise ValueError("resolution_note is required when resolving an incident")
        return self


@dataclass
class Page[T]:
    items: list[T]
    next_cursor: str | None


# ------------------------------------------------------------------ keyset cursors (newest first)


def _encode(ts: datetime, ident: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(f"{ts.isoformat()}|{ident}".encode()).decode().rstrip("=")


def _decode(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        ts, ident = raw.split("|")
        return datetime.fromisoformat(ts), uuid.UUID(ident)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValidationProblem("Invalid cursor") from exc


def _newest_first(stmt: Select[Any], ts_col: Any, id_col: Any, cursor: str | None, limit: int) -> Select[Any]:
    if cursor:
        ts, ident = _decode(cursor)
        stmt = stmt.where(or_(ts_col < ts, and_(ts_col == ts, id_col < ident)))
    return stmt.order_by(ts_col.desc(), id_col.desc()).limit(max(1, min(limit, MAX_LIMIT)) + 1)


def _page[T](rows: list[T], limit: int, key: Any) -> Page[T]:
    limit = max(1, min(limit, MAX_LIMIT))
    if len(rows) > limit:
        rows = rows[:limit]
        return Page(rows, _encode(*key(rows[-1])))
    return Page(rows, None)


# Public names for other read models (approvals, agent runs, work orders).
newest_first = _newest_first
keyset_page = _page


async def _ancestor_path(ctx: Ctx, kind: str, ident: uuid.UUID | None) -> str | None:
    return None if ident is None else str((await load_asset(ctx, KINDS[kind], ident)).scope_path)


async def _machine(ctx: Ctx, machine_id: uuid.UUID, permission: str) -> Machine:
    machine: Machine = await load_asset(ctx, KINDS["machine"], machine_id)
    await require(ctx, permission, machine.scope_path, "machine", machine_id)
    return machine


# ------------------------------------------------------------------ machine state & telemetry


def _state_out(state: MachineState, machine: Machine) -> MachineStateOut:
    return MachineStateOut(
        machine_id=state.machine_id,
        asset_tag=machine.asset_tag,
        name=machine.name,
        line_id=machine.line_id,
        state=state.state,
        health_score=state.health_score,
        active_anomalies=state.active_anomalies,
        last_readings=state.last_readings,
        operating_hours=state.operating_hours,
        production_count=state.production_count,
        last_error_code=state.last_error_code,
        observed_at=state.observed_at,
    )


async def list_machine_states(
    ctx: Ctx,
    *,
    factory_id: uuid.UUID | None,
    line_id: uuid.UUID | None,
    state: str | None,
    max_health: float | None,
    cursor: str | None,
    limit: int,
) -> Page[MachineStateOut]:
    stmt = select(MachineState, Machine).join(Machine, Machine.id == MachineState.machine_id)
    predicate = scope_filter(Machine.scope_path, ctx.principal.allowed_paths("telemetry:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    for kind, ident in (("factory", factory_id), ("line", line_id)):
        path = await _ancestor_path(ctx, kind, ident)
        if path:
            stmt = stmt.where(Machine.scope_path.op("<@")(path))
    if state:
        stmt = stmt.where(MachineState.state == state)
    if max_health is not None:
        stmt = stmt.where(MachineState.health_score <= max_health)
    if cursor:
        try:
            after = uuid.UUID(bytes=base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        except ValueError as exc:
            raise ValidationProblem("Invalid cursor") from exc
        stmt = stmt.where(MachineState.machine_id > after)
    limit = max(1, min(limit, MAX_LIMIT))
    rows = (await ctx.session.execute(stmt.order_by(MachineState.machine_id).limit(limit + 1))).all()
    items = [_state_out(s, m) for s, m in rows[:limit]]
    nxt = None
    if len(rows) > limit:
        nxt = base64.urlsafe_b64encode(items[-1].machine_id.bytes).decode().rstrip("=")
    return Page(items, nxt)


async def get_machine_state(ctx: Ctx, machine_id: uuid.UUID) -> MachineStateOut:
    machine = await _machine(ctx, machine_id, "telemetry:read")
    state = await ctx.session.get(MachineState, machine_id)
    if state is None:
        raise NotFoundError("No telemetry has been received for this machine yet")
    return _state_out(state, machine)


def _auto_bin(span_s: float) -> int:
    """Smallest 'nice' bin giving at most ~720 points."""
    for b in (1, 5, 10, 30, 60, 300, 900, 3600, 21600, 86400):
        if span_s / b <= 720:
            return b
    return 86400


async def telemetry_series(
    ctx: Ctx,
    machine_id: uuid.UUID,
    *,
    sensor_type: str,
    start: datetime | None,
    end: datetime | None,
    bin_seconds: int | None,
) -> TelemetryOut:
    machine = await _machine(ctx, machine_id, "telemetry:read")
    end = end or datetime.now(UTC)
    start = start or end - timedelta(hours=1)
    if start.tzinfo is None or end.tzinfo is None:
        raise ValidationProblem("from and to must include a timezone")
    if end <= start:
        raise ValidationProblem("to must be after from")
    if end - start > MAX_RANGE:
        raise ValidationProblem(f"The time range may not exceed {MAX_RANGE.days} days")
    span = (end - start).total_seconds()
    restriction = ctx.principal.field_restriction("telemetry:read", machine.scope_path)
    aggregate_only = restriction is not None and "raw" not in restriction
    bin_s = bin_seconds or _auto_bin(span)
    if aggregate_only and bin_s < AGGREGATE_MIN_BIN_S:
        if bin_seconds is None:
            bin_s = AGGREGATE_MIN_BIN_S
        else:
            await audit.record_denial(ctx, "telemetry:read", "machine", machine_id)
            raise ForbiddenError(f"Your role may read telemetry in bins of at least {AGGREGATE_MIN_BIN_S} seconds")
    if span / bin_s > MAX_POINTS:
        raise ValidationProblem(f"At most {MAX_POINTS} points per request: widen bin_seconds or narrow the range")
    points: list[SeriesPoint] = await store().series(
        ctx.session, ctx.org_id, machine_id, sensor_type, start, end, bin_s
    )
    return TelemetryOut(
        machine_id=machine_id,
        sensor_type=sensor_type,
        start=start,
        end=end,
        bin_seconds=bin_s,
        points=[SeriesPointOut(ts=p.ts, avg=p.avg, min=p.min, max=p.max, n=p.n) for p in points],
    )


async def line_health(ctx: Ctx, line_id: uuid.UUID, *, start: datetime | None, end: datetime | None) -> LineHealthOut:
    """Availability and sensor extremes per machine over a period (default: the last 24 hours), from the
    time-series store, joined with live state and the period's anomaly counts from Postgres."""
    line = await load_asset(ctx, KINDS["line"], line_id)
    await require(ctx, "telemetry:read", line.scope_path, "line", line_id)  # aggregates: allowed for executives
    end = end or datetime.now(UTC)
    start = start or end - timedelta(hours=24)
    if start.tzinfo is None or end.tzinfo is None:
        raise ValidationProblem("from and to must include a timezone")
    if end <= start:
        raise ValidationProblem("to must be after from")
    if end - start > MAX_RANGE:
        raise ValidationProblem(f"The time range may not exceed {MAX_RANGE.days} days")
    stats = {h.machine_id: h for h in await store().line_health(ctx.session, ctx.org_id, line_id, start, end)}
    machines = (
        await ctx.session.execute(
            select(Machine, MachineState)
            .outerjoin(MachineState, MachineState.machine_id == Machine.id)
            .where(Machine.line_id == line_id)
            .order_by(Machine.asset_tag)
        )
    ).all()
    counts = dict(
        (
            await ctx.session.execute(
                select(MachineAnomaly.machine_id, func.count())
                .where(
                    MachineAnomaly.line_id == line_id,
                    MachineAnomaly.window_end >= start,
                    MachineAnomaly.window_start < end,
                )
                .group_by(MachineAnomaly.machine_id)
            )
        ).all()
    )
    out = []
    for machine, state in machines:
        h = stats.get(machine.id)
        out.append(
            MachineHealthOut(
                machine_id=machine.id,
                asset_tag=machine.asset_tag,
                name=machine.name,
                state=state.state if state else None,
                health_score=state.health_score if state else None,
                messages=h.messages if h else 0,
                availability=h.availability if h else None,
                max_temperature=h.max_temperature if h else None,
                max_vibration=h.max_vibration if h else None,
                anomalies=int(counts.get(machine.id, 0)),
            )
        )
    known = [m.availability for m in out if m.availability is not None]
    return LineHealthOut(
        line_id=line_id,
        start=start,
        end=end,
        availability=sum(known) / len(known) if known else None,
        machines=out,
    )


# ------------------------------------------------------------------ anomalies


async def list_anomalies(
    ctx: Ctx,
    *,
    factory_id: uuid.UUID | None,
    line_id: uuid.UUID | None,
    machine_id: uuid.UUID | None,
    incident_id: uuid.UUID | None,
    status: str | None,
    min_severity: Severity | None,
    anomaly_type: AnomalyType | None,
    since: datetime | None,
    cursor: str | None,
    limit: int,
) -> Page[MachineAnomaly]:
    stmt = select(MachineAnomaly)
    predicate = scope_filter(MachineAnomaly.scope_path, ctx.principal.allowed_paths("anomaly:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    for kind, ident in (("factory", factory_id), ("line", line_id), ("machine", machine_id)):
        path = await _ancestor_path(ctx, kind, ident)
        if path:
            stmt = stmt.where(MachineAnomaly.scope_path.op("<@")(path))
    if incident_id:
        stmt = stmt.where(MachineAnomaly.incident_id == incident_id)
    if status:
        stmt = stmt.where(MachineAnomaly.status == status)
    if min_severity:
        stmt = stmt.where(MachineAnomaly.severity.in_([s.value for s in Severity if s.rank >= min_severity.rank]))
    if anomaly_type:
        stmt = stmt.where(MachineAnomaly.anomaly_type == anomaly_type.value)
    if since:
        stmt = stmt.where(MachineAnomaly.window_start >= since)
    stmt = _newest_first(stmt, MachineAnomaly.window_start, MachineAnomaly.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return _page(rows, limit, lambda a: (a.window_start, a.id))


async def _anomaly(ctx: Ctx, anomaly_id: uuid.UUID) -> MachineAnomaly:
    row = await ctx.session.get(MachineAnomaly, anomaly_id)
    if row is None or not ctx.principal.has("anomaly:read", row.scope_path):
        raise NotFoundError("Anomaly not found")
    return row


async def get_anomaly(ctx: Ctx, anomaly_id: uuid.UUID) -> MachineAnomaly:
    return await _anomaly(ctx, anomaly_id)


async def acknowledge_anomaly(ctx: Ctx, anomaly_id: uuid.UUID) -> MachineAnomaly:
    row = await _anomaly(ctx, anomaly_id)
    await require(ctx, "anomaly:update", row.scope_path, "anomaly", anomaly_id)
    if row.status == "ACKNOWLEDGED":
        return row  # idempotent
    row.status = "ACKNOWLEDGED"
    row.acknowledged_by = ctx.principal.user_id
    row.acknowledged_at = datetime.now(UTC)
    await audit.record(ctx, "anomaly.acknowledge", "anomaly", anomaly_id, details={"machine_id": str(row.machine_id)})
    await ctx.session.flush()
    return row


# ------------------------------------------------------------------ incidents


async def list_incidents(
    ctx: Ctx,
    *,
    factory_id: uuid.UUID | None,
    line_id: uuid.UUID | None,
    status: IncidentStatus | None,
    open_only: bool,
    min_severity: Severity | None,
    cursor: str | None,
    limit: int,
    category: str | None = None,
) -> Page[Incident]:
    stmt = select(Incident)
    predicate = scope_filter(Incident.scope_path, ctx.principal.allowed_paths("incident:read"), include_ancestors=True)
    if predicate is not None:
        stmt = stmt.where(predicate)
    if factory_id:
        await _ancestor_path(ctx, "factory", factory_id)  # 404 when not visible
        stmt = stmt.where(Incident.factory_id == factory_id)
    if line_id:
        line_path = await _ancestor_path(ctx, "line", line_id)
        # The line's own incidents plus factory-wide ones that cover it.
        stmt = stmt.where(or_(Incident.line_id == line_id, Incident.scope_path.op("@>")(line_path)))
    if status:
        stmt = stmt.where(Incident.status == status.value)
    elif open_only:
        stmt = stmt.where(Incident.status != IncidentStatus.RESOLVED.value)
    if min_severity:
        stmt = stmt.where(Incident.severity.in_([s.value for s in Severity if s.rank >= min_severity.rank]))
    if category:
        stmt = stmt.where(Incident.category == category)
    stmt = _newest_first(stmt, Incident.opened_at, Incident.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return _page(rows, limit, lambda i: (i.opened_at, i.id))


async def _incident(ctx: Ctx, incident_id: uuid.UUID) -> Incident:
    row = await ctx.session.get(Incident, incident_id)
    if row is None or not ctx.principal.can_see("incident:read", row.scope_path):
        raise NotFoundError("Incident not found")
    return row


async def get_incident(ctx: Ctx, incident_id: uuid.UUID) -> IncidentDetailOut:
    row = await _incident(ctx, incident_id)
    stmt = select(MachineAnomaly).where(MachineAnomaly.incident_id == incident_id)
    predicate = scope_filter(MachineAnomaly.scope_path, ctx.principal.allowed_paths("anomaly:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    anomalies = (await ctx.session.execute(stmt.order_by(MachineAnomaly.window_start).limit(500))).scalars()
    return IncidentDetailOut.model_validate(
        {
            **IncidentOut.model_validate(row).model_dump(),
            "anomalies": [AnomalyOut.model_validate(a) for a in anomalies],
            "details": row.details or {},
        }
    )


async def update_incident(ctx: Ctx, incident_id: uuid.UUID, data: IncidentUpdate, if_match: int) -> Incident:
    row = await _incident(ctx, incident_id)
    await require(ctx, "incident:update", row.scope_path, "incident", incident_id)
    if row.version != if_match:
        raise PreconditionFailedError(f"Current version is {row.version}")
    if row.status == IncidentStatus.RESOLVED.value:
        raise ConflictError("Resolved incidents are closed; a new anomaly opens a new incident")
    changes: dict[str, Any] = {}
    if data.status is not None and data.status.value != row.status:
        changes["status"] = {"from": row.status, "to": data.status.value}
        row.status = data.status.value
        if data.status is IncidentStatus.RESOLVED:
            row.resolved_at = datetime.now(UTC)
    if data.resolution_note is not None and data.resolution_note != row.resolution_note:
        changes["resolution_note"] = True
        row.resolution_note = data.resolution_note
    if not changes:
        return row
    row.version += 1
    row.updated_by = ctx.principal.user_id
    row.updated_at = func.now()
    await audit.record(ctx, "incident.update", "incident", incident_id, details=changes)
    await ctx.session.flush()
    await ctx.session.refresh(row)
    return row
