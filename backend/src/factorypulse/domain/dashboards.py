"""Dashboard summary (M7): one scope-aware read model for the Executive Dashboard (whole organization) and the
Factory Overview (``factory_id``).

Each section reads one domain and is computed only when the caller holds that domain's read permission; otherwise
it is ``null`` and the UI hides the tile. Every query is restricted to the caller's scopes for that permission (on
top of RLS), so a factory-scoped Plant Manager's "organization" totals are their factory's. Production factors are
weighted as in ``production.metrics_summary``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel
from sqlalchemy import text

from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.context import Ctx
from factorypulse.domain.production import LINE_FACTORY_CTE
from factorypulse.domain.supply import items_at_risk

OPEN_WO = ("REQUESTED", "APPROVED", "SCHEDULED", "IN_PROGRESS")
OPEN_PO = ("APPROVED", "SENT", "PARTIALLY_RECEIVED", "DELAYED")


class ProductionTotals(BaseModel):
    key: str | None = None  # factory/line id, or the local date for the trend
    label: str | None = None
    units_produced: int
    units_target: int
    units_scrapped: int
    attainment: float | None
    availability: float | None
    performance: float | None
    quality: float | None
    oee: float | None
    downtime_minutes: int


class ProductionSection(BaseModel):
    totals: ProductionTotals
    breakdown: list[ProductionTotals]  # per factory (organization view) or per line (factory view)
    trend: list[ProductionTotals]  # per local day


class IncidentSection(BaseModel):
    open_by_severity: dict[str, int]
    open_by_category: dict[str, int]
    opened: int
    resolved: int
    mean_hours_to_resolve: float | None


class FleetMachine(BaseModel):
    machine_id: uuid.UUID
    asset_tag: str
    name: str
    state: str
    health_score: float
    active_anomalies: int


class FleetSection(BaseModel):
    machines: int
    reporting: int
    by_state: dict[str, int]
    mean_health: float | None
    below_60: int
    worst: list[FleetMachine]


class MaintenanceSection(BaseModel):
    open_by_priority: dict[str, int]
    overdue: int
    completed: int


class QualitySection(BaseModel):
    defect_units: int
    top_defects: list[dict[str, Any]]
    sampled_units: int | None
    defect_rate: float | None


class SupplySection(BaseModel):
    at_risk_by_severity: dict[str, int]
    at_risk: list[dict[str, Any]]
    open_purchase_orders: int | None
    open_purchase_value: float | None
    delayed_purchase_orders: int | None
    suppliers_by_status: dict[str, int] | None


class ApprovalSection(BaseModel):
    pending: int
    pending_by_type: dict[str, int]
    pending_amount: float


class AgentSection(BaseModel):
    runs: int
    by_status: dict[str, int]
    cost_usd: float
    mean_seconds: float | None


class DashboardSummary(BaseModel):
    factory_id: uuid.UUID | None
    start: datetime
    end: datetime
    production: ProductionSection | None
    incidents: IncidentSection | None
    fleet: FleetSection | None
    maintenance: MaintenanceSection | None
    quality: QualitySection | None
    supply: SupplySection | None
    approvals: ApprovalSection | None
    agents: AgentSection | None


def _scope(ctx: Ctx, permission: str, column: str, factory_path: str | None) -> tuple[str, dict[str, Any]] | None:
    """SQL fragment restricting ``column`` (an ltree) to the caller's scopes and the factory; ``None`` = no access."""
    paths = ctx.principal.allowed_paths(permission)
    if paths == []:
        return None
    sql = ""
    params: dict[str, Any] = {}
    if paths is not None:
        sql += f" AND {column} <@ ANY(CAST(:paths AS ltree[]))"
        params["paths"] = list(paths)
    if factory_path is not None:
        sql += f" AND {column} <@ CAST(:factory_path AS ltree)"
        params["factory_path"] = factory_path
    return sql, params


async def _rows(ctx: Ctx, sql: str, params: dict[str, Any]) -> list[Any]:
    return list((await ctx.session.execute(text(sql), params)).all())


# ------------------------------------------------------------------ production

_PRODUCTION_SQL = (
    LINE_FACTORY_CTE
    + """
SELECT {key} AS key, min({label}) AS label,
       sum(pm.units_produced) AS produced, sum(pm.units_target) AS target, sum(pm.units_scrapped) AS scrapped,
       sum(pm.downtime_minutes) AS downtime, avg(pm.availability) AS a,
       sum(pm.performance * pm.availability * pm.units_target)
           / nullif(sum(pm.availability * pm.units_target) FILTER (WHERE pm.performance IS NOT NULL), 0) AS p
FROM production_metrics pm
JOIN lf ON lf.line_id = pm.line_id
WHERE pm.granularity = 'HOUR' AND pm.period_start >= :start AND pm.period_start < :end {scope}
GROUP BY {key}
ORDER BY 1
"""
)


def _totals(r: Any) -> ProductionTotals:
    produced, scrapped, target = int(r.produced or 0), int(r.scrapped or 0), int(r.target or 0)
    a = float(r.a) if r.a is not None else None
    p = min(1.0, float(r.p)) if r.p is not None else None
    q = (produced - scrapped) / produced if produced else None
    oee = a * p * q if a is not None and p is not None and q is not None else None
    return ProductionTotals(
        key=None if r.key is None else str(r.key),
        label=r.label,
        units_produced=produced,
        units_target=target,
        units_scrapped=scrapped,
        attainment=round(produced / target, 4) if target else None,
        availability=None if a is None else round(a, 4),
        performance=None if p is None else round(p, 4),
        quality=None if q is None else round(q, 4),
        oee=None if oee is None else round(oee, 4),
        downtime_minutes=int(r.downtime or 0),
    )


async def _production(ctx: Ctx, factory_path: str | None, start: datetime, end: datetime) -> ProductionSection | None:
    scope = _scope(ctx, "production_metric:read", "pm.scope_path", factory_path)
    if scope is None:
        return None
    sql, params = scope
    params = {**params, "start": start, "end": end}

    async def grouped(key: str, label: str) -> list[ProductionTotals]:
        q = _PRODUCTION_SQL.format(key=key, label=label, scope=sql)  # fixed expressions; values are bound
        return [_totals(r) for r in await _rows(ctx, q, params)]

    total = await grouped("NULL::text", "NULL::text")
    breakdown = (
        await grouped("lf.line_id", "lf.line_code || ' — ' || lf.line_name")
        if factory_path is not None
        else await grouped("lf.factory_id", "lf.factory_code || ' — ' || lf.factory_name")
    )
    trend = await grouped("((pm.period_start AT TIME ZONE lf.timezone)::date)::text", "NULL::text")
    empty = ProductionTotals(
        units_produced=0,
        units_target=0,
        units_scrapped=0,
        attainment=None,
        availability=None,
        performance=None,
        quality=None,
        oee=None,
        downtime_minutes=0,
    )
    return ProductionSection(totals=total[0] if total else empty, breakdown=breakdown, trend=trend)


# ------------------------------------------------------------------ the other domains


async def _incidents(ctx: Ctx, factory_path: str | None, start: datetime, end: datetime) -> IncidentSection | None:
    scope = _scope(ctx, "incident:read", "i.scope_path", factory_path)
    if scope is None:
        return None
    sql, params = scope
    params = {**params, "start": start, "end": end}
    open_rows = await _rows(
        ctx,
        f"""SELECT severity, category, count(*) FROM incidents i
            WHERE status <> 'RESOLVED' {sql} GROUP BY 1, 2""",  # noqa: S608 - fragment from _scope
        params,
    )
    by_sev: dict[str, int] = {}
    by_cat: dict[str, int] = {}
    for sev, cat, n in open_rows:
        by_sev[sev] = by_sev.get(sev, 0) + n
        by_cat[cat] = by_cat.get(cat, 0) + n
    row = (
        await _rows(
            ctx,
            f"""SELECT count(*) FILTER (WHERE opened_at >= :start AND opened_at < :end),
                       count(*) FILTER (WHERE resolved_at >= :start AND resolved_at < :end),
                       avg(EXTRACT(EPOCH FROM resolved_at - opened_at) / 3600)
                           FILTER (WHERE resolved_at >= :start AND resolved_at < :end)
                FROM incidents i WHERE true {sql}""",  # noqa: S608
            params,
        )
    )[0]
    return IncidentSection(
        open_by_severity=by_sev,
        open_by_category=by_cat,
        opened=row[0],
        resolved=row[1],
        mean_hours_to_resolve=None if row[2] is None else round(float(row[2]), 1),
    )


async def _fleet(ctx: Ctx, factory_path: str | None) -> FleetSection | None:
    scope = _scope(ctx, "telemetry:read", "m.scope_path", factory_path)
    if scope is None:
        return None
    sql, params = scope
    rows = await _rows(
        ctx,
        f"""SELECT m.id, m.asset_tag, m.name, s.state, s.health_score, s.active_anomalies
            FROM machines m LEFT JOIN machine_state s ON s.machine_id = m.id
            WHERE m.archived_at IS NULL {sql}""",  # noqa: S608
        params,
    )
    reporting = [r for r in rows if r.state is not None]
    by_state: dict[str, int] = {}
    for r in reporting:
        by_state[r.state] = by_state.get(r.state, 0) + 1
    worst = sorted(reporting, key=lambda r: (float(r.health_score), r.asset_tag))[:5]
    return FleetSection(
        machines=len(rows),
        reporting=len(reporting),
        by_state=by_state,
        mean_health=round(sum(float(r.health_score) for r in reporting) / len(reporting), 1) if reporting else None,
        below_60=sum(1 for r in reporting if float(r.health_score) < 60),
        worst=[
            FleetMachine(
                machine_id=r.id,
                asset_tag=r.asset_tag,
                name=r.name,
                state=r.state,
                health_score=float(r.health_score),
                active_anomalies=r.active_anomalies,
            )
            for r in worst
        ],
    )


async def _maintenance(ctx: Ctx, factory_path: str | None, start: datetime, end: datetime) -> MaintenanceSection | None:
    scope = _scope(ctx, "maintenance_work_order:read", "w.scope_path", factory_path)
    if scope is None:
        return None
    sql, params = scope
    params = {**params, "start": start, "end": end, "open": list(OPEN_WO)}
    rows = await _rows(
        ctx,
        f"""SELECT priority, count(*) FILTER (WHERE status = ANY(:open)),
                   count(*) FILTER (WHERE status = ANY(:open) AND due_at < now()),
                   count(*) FILTER (WHERE status = 'COMPLETED' AND completed_at >= :start AND completed_at < :end)
            FROM maintenance_work_orders w WHERE true {sql} GROUP BY 1""",  # noqa: S608
        params,
    )
    return MaintenanceSection(
        open_by_priority={r[0]: r[1] for r in rows if r[1]},
        overdue=sum(r[2] for r in rows),
        completed=sum(r[3] for r in rows),
    )


async def _quality(ctx: Ctx, factory_path: str | None, start: datetime, end: datetime) -> QualitySection | None:
    scope = _scope(ctx, "defect:read", "d.scope_path", factory_path)
    if scope is None:
        return None
    sql, params = scope
    params = {**params, "start": start, "end": end}
    top = await _rows(
        ctx,
        f"""SELECT d.defect_code, min(d.category), sum(d.quantity) AS units FROM defects d
            WHERE d.detected_at >= :start AND d.detected_at < :end {sql}
            GROUP BY 1 ORDER BY 3 DESC, 1 LIMIT 5""",  # noqa: S608
        params,
    )
    total = (
        await _rows(
            ctx,
            f"""SELECT coalesce(sum(d.quantity), 0) FROM defects d
                WHERE d.detected_at >= :start AND d.detected_at < :end {sql}""",  # noqa: S608
            params,
        )
    )[0][0]
    sampled = rate = None
    inspections = _scope(ctx, "quality_inspection:read", "qi.scope_path", factory_path)
    if inspections is not None:
        isql, iparams = inspections
        row = (
            await _rows(
                ctx,
                f"""SELECT sum(sample_size), sum(defective_units) FROM quality_inspections qi
                    WHERE inspected_at >= :start AND inspected_at < :end {isql}""",  # noqa: S608
                {**iparams, "start": start, "end": end},
            )
        )[0]
        sampled = int(row[0] or 0)
        rate = round(int(row[1] or 0) / sampled, 4) if sampled else None
    return QualitySection(
        defect_units=int(total),
        top_defects=[{"defect_code": r[0], "category": r[1], "units": int(r[2])} for r in top],
        sampled_units=sampled,
        defect_rate=rate,
    )


def _cover(item: Any) -> tuple[float, str]:
    return (item.days_of_cover if item.days_of_cover is not None else 1e9, item.sku)


async def _supply(ctx: Ctx, factory: Any | None) -> SupplySection | None:
    paths = ctx.principal.allowed_paths("inventory_item:read")
    if paths == []:
        return None
    risk = await items_at_risk(
        ctx.session, factory_ids=[factory.id] if factory is not None else None, scope_paths=paths
    )
    by_sev: dict[str, int] = {}
    for item in risk:
        by_sev[item.severity] = by_sev.get(item.severity, 0) + 1
    factory_path = factory.scope_path if factory is not None else None
    po = _scope(ctx, "purchase_order:read", "po.scope_path", factory_path)
    po_row = None
    if po is not None:
        sql, params = po
        po_row = (
            await _rows(
                ctx,
                f"""SELECT count(*), coalesce(sum(total_amount), 0), count(*) FILTER (WHERE status = 'DELAYED')
                    FROM purchase_orders po WHERE status = ANY(:open) {sql}""",  # noqa: S608
                {**params, "open": list(OPEN_PO)},
            )
        )[0]
    suppliers = None
    if ctx.principal.allowed_paths("supplier:read") != []:  # organization-wide records
        suppliers = {r[0]: r[1] for r in await _rows(ctx, "SELECT status, count(*) FROM suppliers GROUP BY 1", {})}
    serious = [i for i in risk if i.severity in ("HIGH", "CRITICAL")]
    return SupplySection(
        at_risk_by_severity=by_sev,
        at_risk=[i.model_dump(mode="json") for i in sorted(serious, key=_cover)[:5]],
        open_purchase_orders=None if po_row is None else po_row[0],
        open_purchase_value=None if po_row is None else float(po_row[1]),
        delayed_purchase_orders=None if po_row is None else po_row[2],
        suppliers_by_status=suppliers,
    )


async def _approvals(ctx: Ctx, factory_path: str | None) -> ApprovalSection | None:
    scope = _scope(ctx, "approval_request:read", "a.scope_path", factory_path)
    if scope is None:
        return None
    sql, params = scope
    rows = await _rows(
        ctx,
        f"""SELECT action_type, count(*), coalesce(sum(amount), 0) FROM approval_requests a
            WHERE status = 'PENDING' {sql} GROUP BY 1""",  # noqa: S608
        params,
    )
    return ApprovalSection(
        pending=sum(r[1] for r in rows),
        pending_by_type={r[0]: r[1] for r in rows},
        pending_amount=float(sum(r[2] for r in rows)),
    )


async def _agents(ctx: Ctx, factory_path: str | None, start: datetime, end: datetime) -> AgentSection | None:
    scope = _scope(ctx, "agent_run:read", "r.scope_path", factory_path)
    if scope is None:
        return None
    sql, params = scope
    params = {**params, "start": start, "end": end}
    rows = await _rows(
        ctx,
        f"""SELECT r.status, count(*),
                   sum(r.cost_usd + coalesce((SELECT sum(c.cost_usd) FROM agent_runs c WHERE c.parent_run_id = r.id),
                                             0)),
                   avg(EXTRACT(EPOCH FROM r.ended_at - r.started_at))
            FROM agent_runs r
            WHERE r.parent_run_id IS NULL AND r.queued_at >= :start AND r.queued_at < :end {sql}
            GROUP BY 1""",  # noqa: S608
        params,
    )
    runs = sum(r[1] for r in rows)
    timed = [(r[3], r[1]) for r in rows if r[3] is not None]
    return AgentSection(
        runs=runs,
        by_status={r[0]: r[1] for r in rows},
        cost_usd=round(float(sum(r[2] or 0 for r in rows)), 4),
        mean_seconds=round(sum(float(s) * n for s, n in timed) / sum(n for _, n in timed), 1) if timed else None,
    )


async def summary(ctx: Ctx, *, factory_id: uuid.UUID | None, days: int) -> DashboardSummary:
    end = datetime.now(UTC)
    start = end - timedelta(days=days)
    factory = await load_asset(ctx, KINDS["factory"], factory_id) if factory_id else None
    fp = factory.scope_path if factory is not None else None
    return DashboardSummary(
        factory_id=factory_id,
        start=start,
        end=end,
        production=await _production(ctx, fp, start, end),
        incidents=await _incidents(ctx, fp, start, end),
        fleet=await _fleet(ctx, fp),
        maintenance=await _maintenance(ctx, fp, start, end),
        quality=await _quality(ctx, fp, start, end),
        supply=await _supply(ctx, factory),
        approvals=await _approvals(ctx, fp),
        agents=await _agents(ctx, fp, start, end),
    )
