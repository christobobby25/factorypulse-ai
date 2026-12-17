"""Production (doc 05 §2.4): orders, batches, hourly metrics with OEE, and schedule changes.

* Orders are line-scoped. Their status follows a small state machine; *when* and *where* an order runs (start,
  line, priority) changes only through a ``SCHEDULE_CHANGE`` approval (``POST /schedule-changes``), executed here
  by :func:`execute_schedule_change`.
* Metrics are computed by workers (:func:`rollup_hours`) and read-only through the API. Per line and hour:
  availability = running minutes / minutes with telemetry; performance = good + scrapped units / target units for
  the running time; quality = good units / all units; OEE = A x P x Q. Units come from production batches (the MES
  feed), credited to the hour each batch ended; running time comes from telemetry (``ts_minute.running_n``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.bus.postgres import publish
from factorypulse.core.errors import ConflictError, NotFoundError, PreconditionFailedError, ValidationProblem
from factorypulse.db.models import ProductionBatch, ProductionLine, ProductionMetric, ProductionOrder
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import require, scope_filter
from factorypulse.domain.context import Ctx
from factorypulse.domain.maintenance import next_number
from factorypulse.domain.operations import Page, keyset_page, newest_first
from factorypulse.events.models import BusinessSignal, CloudEvent

# Lines with their factory as one MATERIALIZED lookup joined on line_id (M10). Joined table by table, the planner
# estimated the RLS-filtered factories at 1 row and paired every factory with every metric row before matching
# lines: 0.9 s per query for one organization in the large profile (docs/benchmarks.md).
LINE_FACTORY_CTE = """
WITH lf AS MATERIALIZED (
    SELECT pl.id AS line_id, pl.code AS line_code, pl.name AS line_name,
           f.id AS factory_id, f.code AS factory_code, f.name AS factory_name, f.timezone
    FROM production_lines pl JOIN departments d ON d.id = pl.department_id JOIN factories f ON f.id = d.factory_id
)
"""

SOURCE = "/factorypulse/api/production"

OrderStatus = Literal["PLANNED", "RELEASED", "IN_PROGRESS", "ON_HOLD", "COMPLETED", "CANCELLED"]
ORDER_TRANSITIONS: dict[str, set[str]] = {
    "PLANNED": {"RELEASED", "ON_HOLD", "CANCELLED"},
    "RELEASED": {"IN_PROGRESS", "ON_HOLD", "CANCELLED"},
    "IN_PROGRESS": {"ON_HOLD", "COMPLETED"},
    "ON_HOLD": {"RELEASED", "IN_PROGRESS", "CANCELLED"},
    "COMPLETED": set(),
    "CANCELLED": set(),
}
MAX_METRIC_RANGE = timedelta(days=92)


# ------------------------------------------------------------------ schemas


class ProductionOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    order_number: str
    line_id: uuid.UUID
    sku: str
    quantity_planned: int
    quantity_completed: int
    planned_start: datetime
    planned_end: datetime
    due_at: datetime
    status: str
    priority: int
    version: int
    created_at: datetime
    updated_at: datetime


class ProductionOrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id: uuid.UUID
    sku: str = Field(min_length=1, max_length=40)
    quantity_planned: int = Field(gt=0, le=10_000_000)
    planned_start: datetime
    planned_end: datetime
    due_at: datetime
    priority: int = Field(default=3, ge=1, le=5)

    @model_validator(mode="after")
    def _times(self) -> ProductionOrderCreate:
        for t in (self.planned_start, self.planned_end, self.due_at):
            if t.tzinfo is None:
                raise ValueError("Times must include a time zone")
        if self.planned_end <= self.planned_start:
            raise ValueError("planned_end must be after planned_start")
        return self


class ProductionOrderUpdate(BaseModel):
    """Status and quantities. Start, line and priority change through ``POST /schedule-changes`` (approval)."""

    model_config = ConfigDict(extra="forbid")
    status: OrderStatus | None = None
    quantity_planned: int | None = Field(default=None, gt=0, le=10_000_000)


class BatchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    production_order_id: uuid.UUID
    line_id: uuid.UUID
    batch_number: str
    started_at: datetime
    ended_at: datetime | None
    units_produced: int
    units_scrapped: int


class MetricOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    line_id: uuid.UUID
    period_start: datetime
    granularity: str
    units_produced: int
    units_target: int
    units_scrapped: int
    availability: float | None
    performance: float | None
    quality: float | None
    oee: float | None
    downtime_minutes: int


class MetricSummaryOut(BaseModel):
    key: uuid.UUID = Field(description="Factory or line id, per group_by")
    code: str
    name: str
    hours: int
    units_produced: int
    units_target: int
    units_scrapped: int
    attainment: float | None = Field(description="units_produced / units_target")
    availability: float | None
    performance: float | None
    quality: float | None
    oee: float | None
    downtime_minutes: int


# ------------------------------------------------------------------ orders


async def order_signal(session: AsyncSession, order: ProductionOrder, at: datetime | None = None) -> None:
    """Tell the correlator's schedule rule that an order progressed or changed (M9). Keyed by line, so a line's
    signals are evaluated in order."""
    factory_id = await session.scalar(
        text("""SELECT d.factory_id FROM production_lines l JOIN departments d ON d.id = l.department_id
                WHERE l.id = :l"""),
        {"l": order.line_id},
    )
    await publish(
        session,
        "business-events",
        CloudEvent.wrap(
            BusinessSignal(
                kind="PRODUCTION_ORDER",
                entity_id=order.id,
                factory_id=factory_id,
                line_id=order.line_id,
                occurred_at=at or datetime.now(UTC),
            ),
            type="com.factorypulse.business.signal.v1",
            source=SOURCE,
            orgid=order.organization_id,
            factoryid=factory_id,
            subject=f"production-orders/{order.id}",
        ),
        key=f"line:{order.line_id}",
    )


async def _order(ctx: Ctx, order_id: uuid.UUID, *, for_update: bool = False) -> ProductionOrder:
    stmt = select(ProductionOrder).where(ProductionOrder.id == order_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    order = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if order is None or not ctx.principal.has("production_order:read", order.scope_path):
        raise NotFoundError("Production order not found")
    return order


async def list_orders(
    ctx: Ctx,
    *,
    line_id: uuid.UUID | None,
    factory_id: uuid.UUID | None,
    status: str | None,
    open_only: bool,
    cursor: str | None,
    limit: int,
) -> Page[ProductionOrder]:
    stmt = select(ProductionOrder)
    predicate = scope_filter(ProductionOrder.scope_path, ctx.principal.allowed_paths("production_order:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    if line_id:
        stmt = stmt.where(ProductionOrder.line_id == line_id)
    if factory_id:
        factory = await load_asset(ctx, KINDS["factory"], factory_id)
        stmt = stmt.where(ProductionOrder.scope_path.op("<@")(factory.scope_path))
    if status:
        stmt = stmt.where(ProductionOrder.status == status)
    if open_only:
        stmt = stmt.where(ProductionOrder.status.in_(("PLANNED", "RELEASED", "IN_PROGRESS", "ON_HOLD")))
    stmt = newest_first(stmt, ProductionOrder.planned_start, ProductionOrder.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda r: (r.planned_start, r.id))


async def get_order(ctx: Ctx, order_id: uuid.UUID) -> ProductionOrder:
    return await _order(ctx, order_id)


async def create_order(ctx: Ctx, data: ProductionOrderCreate) -> ProductionOrder:
    line: ProductionLine = await load_asset(ctx, KINDS["line"], data.line_id)
    await require(ctx, "production_order:create", line.scope_path, "production_order", None)
    n = await next_number(ctx.session, ctx.org_id, "production_order")
    order = ProductionOrder(
        organization_id=ctx.org_id,
        order_number=f"MO-{n:06d}",
        status="PLANNED",
        scope_path=line.scope_path,
        created_by=ctx.principal.user_id,
        updated_by=ctx.principal.user_id,
        **data.model_dump(),
    )
    ctx.session.add(order)
    await ctx.session.flush()
    await audit.record(ctx, "production_order.create", "production_order", order.id, details={"sku": data.sku})
    return order


async def update_order(ctx: Ctx, order_id: uuid.UUID, data: ProductionOrderUpdate, if_match: int) -> ProductionOrder:
    order = await _order(ctx, order_id, for_update=True)
    await require(ctx, "production_order:update", order.scope_path, "production_order", order.id)
    if order.version != if_match:
        raise PreconditionFailedError(f"Current version is {order.version}")
    changes: dict[str, Any] = {}
    if data.status is not None and data.status != order.status:
        if data.status not in ORDER_TRANSITIONS[order.status]:
            raise ConflictError(f"Cannot move an order from {order.status} to {data.status}")
        changes["status"] = {"from": order.status, "to": data.status}
        order.status = data.status
    if data.quantity_planned is not None and data.quantity_planned != order.quantity_planned:
        if order.status in ("COMPLETED", "CANCELLED"):
            raise ConflictError(f"The order is {order.status}")
        changes["quantity_planned"] = {"from": order.quantity_planned, "to": data.quantity_planned}
        order.quantity_planned = data.quantity_planned
    if not changes:
        return order
    order.version += 1
    order.updated_by = ctx.principal.user_id
    order.updated_at = datetime.now(UTC)
    await ctx.session.flush()
    await audit.record(ctx, "production_order.update", "production_order", order.id, details=changes)
    await order_signal(ctx.session, order)
    return order


async def list_batches(ctx: Ctx, order_id: uuid.UUID) -> list[ProductionBatch]:
    order = await _order(ctx, order_id)
    stmt = (
        select(ProductionBatch)
        .where(ProductionBatch.production_order_id == order.id)
        .order_by(ProductionBatch.started_at)
        .limit(500)
    )
    return list((await ctx.session.execute(stmt)).scalars())


async def get_batch(ctx: Ctx, batch_id: uuid.UUID) -> ProductionBatch:
    batch = await ctx.session.get(ProductionBatch, batch_id)
    if batch is None or not ctx.principal.has("production_order:read", batch.scope_path):
        raise NotFoundError("Batch not found")
    return batch


# ------------------------------------------------------------------ schedule change (executor side)


class ScheduleExecutionError(Exception):
    """Deterministic failure: the order can no longer take this change."""


async def execute_schedule_change(session: AsyncSession, req: Any, payload: Any) -> dict[str, str]:
    """Apply an approved ``SCHEDULE_CHANGE``. The order must be unchanged since the request was made (the request
    recorded its version), so approvers never approve a change against a plan that has since moved."""
    order = (
        await session.execute(
            select(ProductionOrder).where(ProductionOrder.id == payload.production_order_id).with_for_update()
        )
    ).scalar_one_or_none()
    if order is None:
        raise ScheduleExecutionError("production order not found")
    expected = (req.policy or {}).get("target_version")
    if expected is not None and order.version != expected:
        raise ScheduleExecutionError(
            f"order {order.order_number} changed after the request (v{expected} → v{order.version})"
        )
    if order.status not in ("PLANNED", "RELEASED", "IN_PROGRESS", "ON_HOLD"):
        raise ScheduleExecutionError(f"order {order.order_number} is {order.status}")
    before = {
        "line_id": str(order.line_id),
        "planned_start": order.planned_start.isoformat(),
        "priority": order.priority,
    }
    if payload.new_line_id is not None and payload.new_line_id != order.line_id:
        line = await session.get(ProductionLine, payload.new_line_id)
        if line is None or line.archived_at is not None:
            raise ScheduleExecutionError("target line not found or archived")
        if order.status == "IN_PROGRESS":
            raise ScheduleExecutionError("an order in progress cannot move to another line")
        order.line_id = line.id
        order.scope_path = line.scope_path
    if payload.new_planned_start is not None:
        duration = order.planned_end - order.planned_start
        order.planned_start = payload.new_planned_start
        order.planned_end = payload.new_planned_start + duration
    if payload.new_priority is not None:
        order.priority = payload.new_priority
    order.version += 1
    order.updated_at = datetime.now(UTC)
    await session.flush()
    after = {
        "line_id": str(order.line_id),
        "planned_start": order.planned_start.isoformat(),
        "priority": order.priority,
    }
    await session.execute(
        text("""INSERT INTO audit_events (organization_id, actor_type, action, resource_type, resource_id, outcome,
                    details) VALUES (:org, 'SYSTEM', 'production_order.reschedule', 'production_order', :rid, 'SUCCESS',
                    CAST(:details AS jsonb))"""),
        {
            "org": order.organization_id,
            "rid": order.id,
            "details": json.dumps({"before": before, "after": after, "approval_request_id": str(req.id)}),
        },
    )
    await order_signal(session, order)
    return {"type": "production_order", "id": str(order.id), "number": order.order_number}


# ------------------------------------------------------------------ metrics


def _range(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    end = end or datetime.now(UTC)
    start = start or end - timedelta(hours=24)
    if start >= end:
        raise ValidationProblem("'from' must be before 'to'")
    if end - start > MAX_METRIC_RANGE:
        raise ValidationProblem("The range may not exceed 92 days")
    return start, end


async def list_metrics(
    ctx: Ctx,
    *,
    line_id: uuid.UUID | None,
    factory_id: uuid.UUID | None,
    start: datetime | None,
    end: datetime | None,
    granularity: Literal["HOUR", "SHIFT", "DAY"] = "HOUR",
) -> list[ProductionMetric]:
    start, end = _range(start, end)
    stmt = select(ProductionMetric).where(
        ProductionMetric.granularity == granularity,
        ProductionMetric.period_start >= start,
        ProductionMetric.period_start < end,
    )
    predicate = scope_filter(ProductionMetric.scope_path, ctx.principal.allowed_paths("production_metric:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    if line_id:
        line = await load_asset(ctx, KINDS["line"], line_id)
        await require(ctx, "production_metric:read", line.scope_path, "production_metric", None)
        stmt = stmt.where(ProductionMetric.line_id == line_id)
    if factory_id:
        factory = await load_asset(ctx, KINDS["factory"], factory_id)
        stmt = stmt.where(ProductionMetric.scope_path.op("<@")(factory.scope_path))
    stmt = stmt.order_by(ProductionMetric.line_id, ProductionMetric.period_start).limit(10_000)
    return list((await ctx.session.execute(stmt)).scalars())


async def metrics_summary(
    ctx: Ctx, *, group_by: Literal["factory", "line"], start: datetime | None, end: datetime | None
) -> list[MetricSummaryOut]:
    """Totals per factory or line. OEE factors are unit- and time-weighted, not averages of hourly ratios."""
    start, end = _range(start, end)
    paths = ctx.principal.allowed_paths("production_metric:read")
    if paths == []:
        return []
    scope_sql = "" if paths is None else "AND pm.scope_path <@ ANY(CAST(:paths AS ltree[]))"
    key_sql, code_sql, name_sql = (
        ("lf.factory_id", "lf.factory_code", "lf.factory_name")
        if group_by == "factory"
        else ("lf.line_id", "lf.line_code", "lf.factory_code || ' ' || lf.line_code || ' — ' || lf.line_name")
    )
    rows = (
        await ctx.session.execute(
            text(f"""{LINE_FACTORY_CTE}
            SELECT {key_sql} AS key, min({code_sql}) AS code, min({name_sql}) AS name,
                   count(*) AS hours, sum(pm.units_produced) AS produced, sum(pm.units_target) AS target,
                   sum(pm.units_scrapped) AS scrapped, sum(pm.downtime_minutes) AS downtime,
                   sum(pm.availability * 60) AS running_min, count(pm.availability) * 60 AS observed_min,
                   sum(pm.performance * pm.availability * pm.units_target) AS perf_num,
                   sum(pm.availability * pm.units_target) FILTER (WHERE pm.performance IS NOT NULL) AS perf_den
            FROM production_metrics pm
            JOIN lf ON lf.line_id = pm.line_id
            WHERE pm.granularity = 'HOUR' AND pm.period_start >= :start AND pm.period_start < :end {scope_sql}
            GROUP BY {key_sql}
            ORDER BY 2
            """),  # noqa: S608 - fixed column expressions chosen from a Literal; values are bound parameters
            {"start": start, "end": end, **({"paths": list(paths)} if paths is not None else {})},
        )
    ).all()
    out = []
    for r in rows:
        produced, scrapped = int(r.produced or 0), int(r.scrapped or 0)
        availability = float(r.running_min) / r.observed_min if r.observed_min else None
        performance = float(r.perf_num) / float(r.perf_den) if r.perf_den else None
        quality = (produced - scrapped) / produced if produced else None
        oee = (
            availability * performance * quality
            if availability is not None and performance is not None and quality is not None
            else None
        )
        out.append(
            MetricSummaryOut(
                key=r.key,
                code=r.code,
                name=r.name,
                hours=r.hours,
                units_produced=produced,
                units_target=int(r.target or 0),
                units_scrapped=scrapped,
                attainment=round(produced / r.target, 4) if r.target else None,
                availability=None if availability is None else round(availability, 4),
                performance=None if performance is None else round(performance, 4),
                quality=None if quality is None else round(quality, 4),
                oee=None if oee is None else round(oee, 4),
                downtime_minutes=int(r.downtime or 0),
            )
        )
    return out


# ------------------------------------------------------------------ rollups (workers)

ROLLUP_SQL = text("""
WITH hours AS (
    SELECT generate_series(date_trunc('hour', CAST(:start AS timestamptz)),
                           date_trunc('hour', CAST(:end AS timestamptz)), interval '1 hour') AS h
),
tele AS (   -- one sensor type per machine-minute is enough to count observed and running minutes
    SELECT m.line_id, date_trunc('hour', t.minute) AS h,
           count(*) AS observed_machine_min,
           sum(CASE WHEN t.running_n * 2 >= t.n THEN 1 ELSE 0 END) AS running_machine_min,
           count(DISTINCT t.minute) AS observed_min,
           count(DISTINCT t.machine_id) AS machines
    FROM ts_minute t JOIN machines m ON m.id = t.machine_id
    WHERE t.sensor_type = 'TEMPERATURE' AND t.minute >= date_trunc('hour', CAST(:start AS timestamptz))
      AND t.minute < date_trunc('hour', CAST(:end AS timestamptz)) + interval '1 hour'
    GROUP BY 1, 2
),
units AS (
    SELECT b.line_id, date_trunc('hour', b.ended_at) AS h,
           sum(b.units_produced) AS produced, sum(b.units_scrapped) AS scrapped
    FROM production_batches b
    WHERE b.ended_at >= date_trunc('hour', CAST(:start AS timestamptz))
      AND b.ended_at < date_trunc('hour', CAST(:end AS timestamptz)) + interval '1 hour'
    GROUP BY 1, 2
),
merged AS (
    SELECT pl.id AS line_id, pl.scope_path, pl.target_units_per_hour AS target, hours.h,
           tele.observed_machine_min, tele.running_machine_min, tele.observed_min,
           coalesce(units.produced, 0) AS produced, coalesce(units.scrapped, 0) AS scrapped
    FROM production_lines pl CROSS JOIN hours
    LEFT JOIN tele ON tele.line_id = pl.id AND tele.h = hours.h
    LEFT JOIN units ON units.line_id = pl.id AND units.h = hours.h
    WHERE pl.archived_at IS NULL AND (tele.line_id IS NOT NULL OR units.line_id IS NOT NULL)
),
computed AS (
    SELECT *,
           CASE WHEN observed_machine_min > 0 THEN running_machine_min::numeric / observed_machine_min END AS a,
           -- target units for the time the line was observed (a partial hour gets a partial target)
           round(target * coalesce(observed_min, 60) / 60.0)::int AS t_units
    FROM merged
)
INSERT INTO production_metrics AS pm (id, organization_id, line_id, period_start, granularity, units_produced,
    units_target, units_scrapped, availability, performance, quality, oee, downtime_minutes, computed_at, scope_path)
SELECT gen_random_uuid(), CAST(:org AS uuid), line_id, h, 'HOUR', produced, t_units, scrapped,
       round(a, 4),
       CASE WHEN a > 0 AND t_units > 0 THEN round(least(1, produced / (t_units * a)), 4) END,
       CASE WHEN produced > 0 THEN round((produced - scrapped)::numeric / produced, 4) END,
       CASE WHEN a > 0 AND t_units > 0 AND produced > 0
            THEN round(a * least(1, produced / (t_units * a)) * (produced - scrapped)::numeric / produced, 4) END,
       CASE WHEN observed_min > 0 THEN round((1 - coalesce(a, 0)) * observed_min)::int ELSE 0 END,
       now(), scope_path
FROM computed
ON CONFLICT (organization_id, line_id, granularity, period_start) DO UPDATE SET
    units_produced = EXCLUDED.units_produced, units_target = EXCLUDED.units_target,
    units_scrapped = EXCLUDED.units_scrapped, availability = EXCLUDED.availability,
    performance = EXCLUDED.performance, quality = EXCLUDED.quality, oee = EXCLUDED.oee,
    downtime_minutes = EXCLUDED.downtime_minutes, computed_at = now()
""")


async def rollup_hours(session: AsyncSession, org_id: uuid.UUID, start: datetime, end: datetime) -> int:
    """Recompute hourly metrics for every active line of one tenant in ``[start, end]`` (idempotent upsert).
    The caller sets the tenant context."""
    result = await session.execute(ROLLUP_SQL, {"org": org_id, "start": start, "end": end})
    return int(getattr(result, "rowcount", 0) or 0)


# SHIFT and DAY rows are rolled up from HOUR rows in the factory's local time: days start at local midnight,
# shifts at 06:00, 14:00 and 22:00 local. Factors are weighted as in ``metrics_summary`` (availability by observed
# hours, performance by available target units), not averaged from hourly ratios.
PERIOD_ROLLUP_SQL = text("""
WITH hourly AS (
    SELECT pm.line_id, pm.scope_path, f.timezone AS tz, pm.units_produced, pm.units_target, pm.units_scrapped,
           pm.availability, pm.performance, pm.downtime_minutes, pm.period_start AT TIME ZONE f.timezone AS lt
    FROM production_metrics pm
    JOIN production_lines pl ON pl.id = pm.line_id
    JOIN departments d ON d.id = pl.department_id
    JOIN factories f ON f.id = d.factory_id
    WHERE pm.organization_id = CAST(:org AS uuid)   -- explicit, not only RLS: owner connections (seed) bypass it
      AND pm.granularity = 'HOUR' AND pm.period_start >= :start AND pm.period_start < :end
),
bucketed AS (
    SELECT h.*, 'DAY' AS g, date_trunc('day', lt) AT TIME ZONE tz AS ps FROM hourly h
    UNION ALL
    SELECT h.*, 'SHIFT',
           (date_trunc('day', lt - interval '6 hours') + interval '6 hours'
            + floor(extract(epoch FROM lt - interval '6 hours' - date_trunc('day', lt - interval '6 hours'))
                    / 28800) * interval '8 hours') AT TIME ZONE tz
    FROM hourly h
),
agg AS (
    SELECT line_id, min(scope_path::text) AS scope_path, g, ps,
           sum(units_produced) AS produced, sum(units_target) AS target, sum(units_scrapped) AS scrapped,
           sum(downtime_minutes) AS downtime, avg(availability) AS a,
           sum(performance * availability * units_target) / nullif(
               sum(availability * units_target) FILTER (WHERE performance IS NOT NULL), 0) AS p
    FROM bucketed
    WHERE ps >= :start   -- only periods wholly inside the window: earlier ones would be partial sums
    GROUP BY line_id, g, ps
)
INSERT INTO production_metrics AS pm (id, organization_id, line_id, period_start, granularity, units_produced,
    units_target, units_scrapped, availability, performance, quality, oee, downtime_minutes, computed_at, scope_path)
SELECT gen_random_uuid(), CAST(:org AS uuid), line_id, ps, g, produced, target, scrapped,
       round(a, 4), round(least(1, p), 4),
       CASE WHEN produced > 0 THEN round((produced - scrapped)::numeric / produced, 4) END,
       CASE WHEN produced > 0 AND a IS NOT NULL AND p IS NOT NULL
            THEN round(a * least(1, p) * (produced - scrapped)::numeric / produced, 4) END,
       downtime, now(), CAST(scope_path AS ltree)
FROM agg
ON CONFLICT (organization_id, line_id, granularity, period_start) DO UPDATE SET
    units_produced = EXCLUDED.units_produced, units_target = EXCLUDED.units_target,
    units_scrapped = EXCLUDED.units_scrapped, availability = EXCLUDED.availability,
    performance = EXCLUDED.performance, quality = EXCLUDED.quality, oee = EXCLUDED.oee,
    downtime_minutes = EXCLUDED.downtime_minutes, computed_at = now()
""")


async def rollup_periods(session: AsyncSession, org_id: uuid.UUID, start: datetime, end: datetime) -> int:
    """Recompute the SHIFT and DAY rows of every period that overlaps ``[start, end)``. The window is widened by
    a day (25 h: a DST day) so the earliest period is rebuilt from all of its hours."""
    result = await session.execute(PERIOD_ROLLUP_SQL, {"org": org_id, "start": start - timedelta(hours=25), "end": end})
    return int(getattr(result, "rowcount", 0) or 0)
