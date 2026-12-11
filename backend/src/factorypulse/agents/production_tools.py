"""Production Intelligence tools (doc 06 §2): output against target, OEE, line comparison and open orders, plus
one ✎ tool that proposes a schedule change (a *pending* approval request; the validators in
``domain.approvals`` apply)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import text

from factorypulse.agents.gateway import RunContext, ToolSpec
from factorypulse.agents.maintenance_tools import _Args, _evidence, _iso, _origin, _proposal_result
from factorypulse.domain import approvals, production, supply
from factorypulse.domain.context import Ctx


class FactoryMetricsArgs(_Args):
    hours: int = Field(default=24, ge=1, le=720, description="Look-back window ending now")


class LineMetricsArgs(_Args):
    line_id: uuid.UUID
    hours: int = Field(default=24, ge=1, le=720)


class CompareLinesArgs(_Args):
    hours: int = Field(default=24, ge=1, le=720)
    sort_by: Literal["oee", "attainment", "downtime_minutes"] = "oee"


class OrdersArgs(_Args):
    line_id: uuid.UUID | None = None
    factory_id: uuid.UUID | None = None
    material_item_id: uuid.UUID | None = Field(
        default=None, description="Only orders on lines that consumed this inventory item in the last 30 days"
    )
    open_only: bool = True
    limit: int = Field(default=20, ge=1, le=50)


class ScheduleProposalArgs(_Args):
    production_order_id: uuid.UUID
    incident_id: uuid.UUID | None = None
    new_planned_start: datetime | None = None
    new_line_id: uuid.UUID | None = None
    new_priority: int | None = Field(default=None, ge=1, le=5)
    reason: str = Field(min_length=3, max_length=2000)
    justification: str = Field(min_length=3, max_length=2000)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)


def _summary(row: production.MetricSummaryOut) -> dict[str, Any]:
    return row.model_dump(mode="json")


async def get_factory_metrics(ctx: Ctx, args: FactoryMetricsArgs, run: RunContext) -> dict[str, Any]:
    end = datetime.now(UTC)
    rows = await production.metrics_summary(ctx, group_by="factory", start=end - timedelta(hours=args.hours), end=end)
    return {"hours": args.hours, "factories": [_summary(r) for r in rows]}


async def get_production_metrics(ctx: Ctx, args: LineMetricsArgs, run: RunContext) -> dict[str, Any]:
    end = datetime.now(UTC)
    rows = await production.list_metrics(
        ctx, line_id=args.line_id, factory_id=None, start=end - timedelta(hours=args.hours), end=end
    )
    produced = sum(r.units_produced for r in rows)
    target = sum(r.units_target for r in rows)
    scrapped = sum(r.units_scrapped for r in rows)
    oees = [r.oee for r in rows if r.oee is not None]
    return {
        "line_id": str(args.line_id),
        "hours_with_data": len(rows),
        "units_produced": produced,
        "units_target": target,
        "units_scrapped": scrapped,
        "attainment": round(produced / target, 4) if target else None,
        "scrap_rate": round(scrapped / produced, 4) if produced else None,
        "mean_oee": round(sum(oees) / len(oees), 4) if oees else None,
        "downtime_minutes": sum(r.downtime_minutes for r in rows),
        "recent": [
            {
                "hour": _iso(r.period_start),
                "produced": r.units_produced,
                "target": r.units_target,
                "scrapped": r.units_scrapped,
                "oee": r.oee,
            }
            for r in rows[-12:]
        ],
    }


async def compare_lines(ctx: Ctx, args: CompareLinesArgs, run: RunContext) -> dict[str, Any]:
    end = datetime.now(UTC)
    rows = await production.metrics_summary(ctx, group_by="line", start=end - timedelta(hours=args.hours), end=end)
    reverse = args.sort_by == "downtime_minutes"

    def key(r: production.MetricSummaryOut) -> float:
        value = getattr(r, args.sort_by)
        return float(value) if value is not None else (-1.0 if reverse else 2.0)

    ranked = sorted(rows, key=key, reverse=reverse)
    return {"hours": args.hours, "sort_by": args.sort_by, "lines": [_summary(r) for r in ranked[:30]]}


async def get_production_orders(ctx: Ctx, args: OrdersArgs, run: RunContext) -> dict[str, Any]:
    line_ids: list[uuid.UUID] | None = None
    if args.material_item_id is not None:
        await supply.get_item(ctx, args.material_item_id)  # in tenant and scope, or not_found
        rows = await ctx.session.execute(
            text("""SELECT DISTINCT b.line_id FROM batch_material_lots bml
                    JOIN material_lots ml ON ml.id = bml.lot_id
                    JOIN production_batches b ON b.id = bml.batch_id
                    WHERE ml.inventory_item_id = :item AND b.started_at > now() - interval '30 days'"""),
            {"item": args.material_item_id},
        )
        line_ids = [r[0] for r in rows]
        if args.line_id:
            line_ids = [i for i in line_ids if i == args.line_id]
    orders = []
    for line_id in line_ids if line_ids is not None else [args.line_id]:
        page = await production.list_orders(
            ctx,
            line_id=line_id,
            factory_id=args.factory_id,
            status=None,
            open_only=args.open_only,
            cursor=None,
            limit=args.limit,
        )
        orders.extend(page.items)
    orders.sort(key=lambda o: o.planned_start)
    now = datetime.now(UTC)
    return {
        "orders": [
            {
                "production_order_id": str(o.id),
                "order_number": o.order_number,
                "line_id": str(o.line_id),
                "sku": o.sku,
                "status": o.status,
                "priority": o.priority,
                "quantity_planned": o.quantity_planned,
                "quantity_completed": o.quantity_completed,
                "planned_start": _iso(o.planned_start),
                "planned_end": _iso(o.planned_end),
                "due_at": _iso(o.due_at),
                "slack_hours": round((o.due_at - o.planned_end).total_seconds() / 3600, 1),
                "starts_in_hours": round((o.planned_start - now).total_seconds() / 3600, 1),
            }
            for o in orders[: args.limit]
        ]
    }


async def propose_schedule_change(ctx: Ctx, args: ScheduleProposalArgs, run: RunContext) -> dict[str, Any]:
    payload: dict[str, Any] = {"production_order_id": str(args.production_order_id), "reason": args.reason}
    if args.new_planned_start is not None:
        payload["new_planned_start"] = args.new_planned_start.isoformat()
    if args.new_line_id is not None:
        payload["new_line_id"] = str(args.new_line_id)
    if args.new_priority is not None:
        payload["new_priority"] = args.new_priority
    row = await approvals.create_request(
        ctx,
        action_type="SCHEDULE_CHANGE",
        payload=payload,
        justification=args.justification,
        incident_id=args.incident_id or run.incident_id,
        idempotency_key=run.idempotency_key("propose_schedule_change", args),
        agent=_origin(run),
        evidence=_evidence(run, args.evidence_refs),
    )
    if row.id not in run.approval_request_ids:
        run.approval_request_ids.append(row.id)
    return _proposal_result(row)


GET_FACTORY_METRICS = ToolSpec(
    "get_factory_metrics",
    "Output, target attainment, OEE (availability x performance x quality) and downtime per factory over the "
    "last N hours.",
    ("production_metric:read",),
    FactoryMetricsArgs,
    get_factory_metrics,
)

TOOLS: list[ToolSpec] = [
    GET_FACTORY_METRICS,
    ToolSpec(
        "get_production_metrics",
        "One line's hourly output against target, scrap and OEE over the last N hours, with totals.",
        ("production_metric:read",),
        LineMetricsArgs,
        get_production_metrics,
    ),
    ToolSpec(
        "compare_lines",
        "Every visible line's attainment, OEE and downtime over the last N hours, worst first.",
        ("production_metric:read",),
        CompareLinesArgs,
        compare_lines,
    ),
    ToolSpec(
        "get_production_orders",
        "Production orders (open by default) for a line or factory, or on the lines that consume a material; "
        "with due-date slack.",
        ("production_order:read", "inventory_item:read"),
        OrdersArgs,
        get_production_orders,
    ),
    ToolSpec(
        "propose_schedule_change",
        "Propose moving, re-lining or re-prioritising one production order. Creates a PENDING approval request; "
        "moves past the due date or to another line escalate to a plant manager. Cite evidence_refs.",
        ("approval_request:create", "production_schedule:read"),
        ScheduleProposalArgs,
        propose_schedule_change,
        side_effect=True,
    ),
]
