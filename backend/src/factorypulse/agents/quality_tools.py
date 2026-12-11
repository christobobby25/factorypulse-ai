"""Quality Assurance tools (doc 06 §2): defects, Pareto analysis and correlation of defects with material lots.
Read-only: quality findings recommend inspections; sourcing actions belong to the Supply Chain agent."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import text

from factorypulse.agents.gateway import RunContext, ToolSpec, untrusted
from factorypulse.agents.maintenance_tools import _Args, _iso
from factorypulse.domain import quality
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import require
from factorypulse.domain.context import Ctx


class DefectsArgs(_Args):
    line_id: uuid.UUID | None = None
    machine_id: uuid.UUID | None = None
    lot_id: uuid.UUID | None = None
    category: Literal["DIMENSIONAL", "SURFACE", "MATERIAL", "ASSEMBLY", "FUNCTIONAL"] | None = None
    hours: int = Field(default=24, ge=1, le=720)
    limit: int = Field(default=30, ge=1, le=100)


class ParetoArgs(_Args):
    group_by: Literal["defect_code", "category", "machine", "lot", "supplier", "line"]
    line_id: uuid.UUID | None = None
    factory_id: uuid.UUID | None = None
    hours: int = Field(default=24, ge=1, le=720)
    limit: int = Field(default=10, ge=1, le=50)


class CorrelateArgs(_Args):
    line_id: uuid.UUID
    hours: int = Field(default=24, ge=1, le=720)


async def get_quality_defects(ctx: Ctx, args: DefectsArgs, run: RunContext) -> dict[str, Any]:
    page = await quality.list_defects(
        ctx,
        line_id=args.line_id,
        machine_id=args.machine_id,
        lot_id=args.lot_id,
        category=args.category,
        since=datetime.now(UTC) - timedelta(hours=args.hours),
        cursor=None,
        limit=args.limit,
    )
    return {
        "hours": args.hours,
        "defects": [
            {
                "defect_id": str(d.id),
                "defect_code": d.defect_code,
                "category": d.category,
                "severity": d.severity,
                "quantity": d.quantity,
                "line_id": str(d.line_id),
                "machine_id": str(d.machine_id) if d.machine_id else None,
                "lot_id": str(d.lot_id) if d.lot_id else None,
                "detected_at": _iso(d.detected_at),
                "notes": untrusted(d.notes),
            }
            for d in page.items
        ],
    }


async def get_defect_pareto(ctx: Ctx, args: ParetoArgs, run: RunContext) -> dict[str, Any]:
    end = datetime.now(UTC)
    rows = await quality.pareto(
        ctx,
        group_by=args.group_by,
        start=end - timedelta(hours=args.hours),
        end=end,
        line_id=args.line_id,
        factory_id=args.factory_id,
        limit=args.limit,
    )
    return {
        "group_by": args.group_by,
        "hours": args.hours,
        "line_id": str(args.line_id) if args.line_id else None,
        "rows": [r.model_dump(mode="json") for r in rows],
    }


CORRELATE_SQL = text("""
    WITH win AS (
        SELECT q.id, q.batch_id, q.sample_size FROM quality_inspections q
        WHERE q.line_id = :line AND q.inspected_at > :since
    ),
    lot_defects AS (
        SELECT d.lot_id, sum(d.quantity) AS units, count(*) AS records,
               mode() WITHIN GROUP (ORDER BY d.defect_code) AS top_code
        FROM defects d JOIN win ON win.id = d.inspection_id
        WHERE d.lot_id IS NOT NULL GROUP BY d.lot_id
    ),
    lot_samples AS (
        SELECT bml.lot_id, sum(win.sample_size) AS sampled
        FROM win JOIN batch_material_lots bml ON bml.batch_id = win.batch_id GROUP BY bml.lot_id
    )
    SELECT ld.lot_id, ld.units, ld.records, ld.top_code, ls.sampled, ml.lot_number, ml.received_at,
           ii.id AS item_id, ii.sku, s.id AS supplier_id, s.code AS supplier_code, s.name AS supplier_name,
           s.status AS supplier_status
    FROM lot_defects ld
    JOIN material_lots ml ON ml.id = ld.lot_id
    JOIN inventory_items ii ON ii.id = ml.inventory_item_id
    LEFT JOIN suppliers s ON s.id = ml.supplier_id
    LEFT JOIN lot_samples ls ON ls.lot_id = ld.lot_id
    ORDER BY ld.units DESC, ml.lot_number
    LIMIT 10
""")


async def correlate_defects_with_lots(ctx: Ctx, args: CorrelateArgs, run: RunContext) -> dict[str, Any]:
    """Defect units per material lot on one line, with each lot's share of the line's defect units, the units
    sampled from batches that used it, and its supplier."""
    line = await load_asset(ctx, KINDS["line"], args.line_id)
    await require(ctx, "defect:read", line.scope_path, "defect", None)
    since = datetime.now(UTC) - timedelta(hours=args.hours)
    totals = (
        await ctx.session.execute(
            text("""SELECT coalesce(sum(d.quantity), 0) AS units,
                           coalesce(sum(d.quantity) FILTER (WHERE d.lot_id IS NULL), 0) AS unattributed
                    FROM defects d JOIN quality_inspections q ON q.id = d.inspection_id
                    WHERE q.line_id = :line AND q.inspected_at > :since"""),
            {"line": args.line_id, "since": since},
        )
    ).one()
    rows = (await ctx.session.execute(CORRELATE_SQL, {"line": args.line_id, "since": since})).all()
    total = int(totals.units) or 1
    return {
        "line_id": str(args.line_id),
        "hours": args.hours,
        "defect_units": int(totals.units),
        "unattributed_units": int(totals.unattributed),
        "lots": [
            {
                "lot_id": str(r.lot_id),
                "lot_number": r.lot_number,
                "inventory_item_id": str(r.item_id),
                "sku": r.sku,
                "received_at": _iso(r.received_at),
                "supplier_id": str(r.supplier_id) if r.supplier_id else None,
                "supplier_code": r.supplier_code,
                "supplier_name": r.supplier_name,
                "supplier_status": r.supplier_status,
                "defect_units": int(r.units),
                "defect_records": int(r.records),
                "top_defect_code": r.top_code,
                "share_of_line_defects": round(int(r.units) / total, 3),
                "units_sampled_from_lot_batches": int(r.sampled) if r.sampled is not None else None,
            }
            for r in rows
        ],
    }


TOOLS: list[ToolSpec] = [
    ToolSpec(
        "get_quality_defects",
        "Recorded defects (newest first) filtered by line, machine, lot or category over the last N hours.",
        ("defect:read",),
        DefectsArgs,
        get_quality_defects,
    ),
    ToolSpec(
        "get_defect_pareto",
        "Defect units grouped by defect code, category, machine, lot, supplier or line, largest first, with "
        "cumulative shares.",
        ("defect:read",),
        ParetoArgs,
        get_defect_pareto,
    ),
    ToolSpec(
        "correlate_defects_with_lots",
        "Which material lots (and their suppliers) carry a line's defects over the last N hours.",
        ("defect:read", "inventory_item:read"),
        CorrelateArgs,
        correlate_defects_with_lots,
    ),
]
