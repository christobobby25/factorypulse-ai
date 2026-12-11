"""Supply Chain tools (doc 06 §2): inventory, stock-out risk, suppliers, purchase orders and alternative sourcing,
plus two ✎ tools (purchase request, inventory adjustment) that create *pending* approval requests after the
deterministic validators (quantity within three months of usage, price within 150 % of standard cost, no open
request for the same item)."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import Field, model_validator
from sqlalchemy import select, text

from factorypulse.agents.gateway import RunContext, ToolSpec, untrusted
from factorypulse.agents.maintenance_tools import _Args, _evidence, _iso, _origin, _proposal_result
from factorypulse.db.models import InventoryItem, PurchaseOrderLine, Supplier
from factorypulse.domain import approvals, supply
from factorypulse.domain.context import Ctx


class InventoryArgs(_Args):
    factory_id: uuid.UUID | None = None
    inventory_item_id: uuid.UUID | None = None
    below_reorder_point: bool = False
    q: str | None = Field(default=None, max_length=60, description="SKU or description contains")
    limit: int = Field(default=20, ge=1, le=50)


class AtRiskArgs(_Args):
    factory_id: uuid.UUID | None = None
    horizon_days: int = Field(default=14, ge=1, le=90)


class SupplierArgs(_Args):
    supplier_id: uuid.UUID


class PurchaseOrdersArgs(_Args):
    supplier_id: uuid.UUID | None = None
    factory_id: uuid.UUID | None = None
    inventory_item_id: uuid.UUID | None = None
    open_only: bool = True
    limit: int = Field(default=20, ge=1, le=50)


class AlternativesArgs(_Args):
    inventory_item_id: uuid.UUID
    limit: int = Field(default=5, ge=1, le=10)


class PurchaseLineArgs(_Args):
    inventory_item_id: uuid.UUID
    quantity: float = Field(gt=0, le=1_000_000)
    unit_price: float | None = Field(default=None, ge=0, le=1_000_000)


class PurchaseProposalArgs(_Args):
    supplier_id: uuid.UUID
    factory_id: uuid.UUID
    lines: list[PurchaseLineArgs] = Field(min_length=1, max_length=10)
    incident_id: uuid.UUID | None = None
    reason: str = Field(min_length=3, max_length=2000)
    justification: str = Field(min_length=3, max_length=2000)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)


class AdjustmentProposalArgs(_Args):
    inventory_item_id: uuid.UUID
    quantity_delta: float = Field(ge=-1_000_000, le=1_000_000)
    incident_id: uuid.UUID | None = None
    reason: str = Field(min_length=3, max_length=2000)
    justification: str = Field(min_length=3, max_length=2000)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _nonzero(self) -> AdjustmentProposalArgs:
        if self.quantity_delta == 0:
            raise ValueError("quantity_delta must not be zero")
        return self


def _item(i: InventoryItem) -> dict[str, Any]:
    available = i.quantity_on_hand - i.quantity_reserved
    return {
        "inventory_item_id": str(i.id),
        "factory_id": str(i.factory_id),
        "sku": i.sku,
        "description": i.description,
        "item_type": i.item_type,
        "unit": i.unit,
        "unit_cost": i.unit_cost,
        "quantity_on_hand": i.quantity_on_hand,
        "available": round(available, 3),
        "reorder_point": i.reorder_point,
        "safety_stock": i.safety_stock,
        "daily_usage": i.daily_usage,
        "days_of_cover": round(available / i.daily_usage, 1) if i.daily_usage else None,
        "preferred_supplier_id": str(i.preferred_supplier_id) if i.preferred_supplier_id else None,
    }


async def get_inventory(ctx: Ctx, args: InventoryArgs, run: RunContext) -> dict[str, Any]:
    if args.inventory_item_id is not None:
        return {"items": [_item(await supply.get_item(ctx, args.inventory_item_id))]}
    page = await supply.list_inventory(
        ctx,
        factory_id=args.factory_id,
        item_type=None,
        below_reorder_point=args.below_reorder_point,
        q=args.q,
        cursor=None,
        limit=args.limit,
    )
    return {"items": [_item(i) for i in page.items]}


async def get_inventory_at_risk(ctx: Ctx, args: AtRiskArgs, run: RunContext) -> dict[str, Any]:
    rows = await supply.list_at_risk(ctx, factory_id=args.factory_id, horizon_days=args.horizon_days)
    return {"horizon_days": args.horizon_days, "items": [r.model_dump(mode="json") for r in rows[:20]]}


async def get_supplier_status(ctx: Ctx, args: SupplierArgs, run: RunContext) -> dict[str, Any]:
    row = await supply.get_supplier(ctx, args.supplier_id)
    perf = await supply.supplier_performance(ctx, args.supplier_id)
    return {
        "supplier_id": str(row.id),
        "code": row.code,
        "name": row.name,
        "country": row.country,
        "status": row.status,
        "reliable": row.status not in supply.UNRELIABLE_SUPPLIER,
        "status_note": untrusted(row.status_note),
        "performance": perf.model_dump(mode="json"),
    }


async def get_purchase_orders(ctx: Ctx, args: PurchaseOrdersArgs, run: RunContext) -> dict[str, Any]:
    page = await supply.list_purchase_orders(
        ctx,
        status=None,
        supplier_id=args.supplier_id,
        factory_id=args.factory_id,
        open_only=args.open_only,
        cursor=None,
        limit=50 if args.inventory_item_id else args.limit,
    )
    ids = [po.id for po in page.items]
    lines: dict[uuid.UUID, list[PurchaseOrderLine]] = {}
    if ids:
        for line in (
            await ctx.session.execute(select(PurchaseOrderLine).where(PurchaseOrderLine.purchase_order_id.in_(ids)))
        ).scalars():
            lines.setdefault(line.purchase_order_id, []).append(line)
    out = []
    for po in page.items:
        po_lines = lines.get(po.id, [])
        if args.inventory_item_id and not any(li.inventory_item_id == args.inventory_item_id for li in po_lines):
            continue
        out.append(
            {
                "purchase_order_id": str(po.id),
                "po_number": po.po_number,
                "supplier_id": str(po.supplier_id),
                "factory_id": str(po.factory_id),
                "status": po.status,
                "total_amount": po.total_amount,
                "currency": po.currency,
                "expected_delivery": _iso(po.expected_delivery),
                "promised_delivery": _iso(po.promised_delivery),
                "lines": [
                    {
                        "inventory_item_id": str(li.inventory_item_id),
                        "quantity": li.quantity,
                        "quantity_received": li.quantity_received,
                        "unit_price": li.unit_price,
                    }
                    for li in po_lines
                ],
            }
        )
    return {"purchase_orders": out[: args.limit]}


async def find_alternative_suppliers(ctx: Ctx, args: AlternativesArgs, run: RunContext) -> dict[str, Any]:
    """Suppliers in good standing that could source the item: those that delivered lots of it before (qualified),
    then those that supply items of the same type (would need qualification). Ranked by reliability per day of
    lead time."""
    item = await supply.get_item(ctx, args.inventory_item_id)
    if not ctx.principal.has_anywhere("supplier:read"):
        return {"inventory_item_id": str(item.id), "candidates": [], "note": "no supplier access"}
    rows = await ctx.session.execute(
        text("""
            SELECT s.id, s.code, s.name, s.country, s.status, s.on_time_delivery_rate AS otd, s.quality_rating AS q,
                   s.lead_time_days AS lead,
                   EXISTS (SELECT 1 FROM material_lots ml WHERE ml.supplier_id = s.id
                           AND ml.inventory_item_id = :item) AS delivered_item,
                   EXISTS (SELECT 1 FROM inventory_items ii WHERE ii.preferred_supplier_id = s.id
                           AND ii.item_type = :type) AS same_type
            FROM suppliers s
            WHERE s.status NOT IN ('DISRUPTED', 'INACTIVE') AND s.id IS DISTINCT FROM :preferred
        """),
        {"item": item.id, "type": item.item_type, "preferred": item.preferred_supplier_id},
    )
    candidates = []
    for r in rows:
        if not (r.delivered_item or r.same_type):
            continue
        score = float(r.otd) * float(r.q) / 5 / max(1, r.lead)
        candidates.append(
            {
                "supplier_id": str(r.id),
                "code": r.code,
                "name": r.name,
                "country": r.country,
                "status": r.status,
                "on_time_delivery_rate": float(r.otd),
                "quality_rating": float(r.q),
                "lead_time_days": r.lead,
                "qualification": "delivered this item before"
                if r.delivered_item
                else "supplies the same item type; needs qualification",
                "score": round(score, 4),
            }
        )
    candidates.sort(key=lambda c: (c["qualification"] != "delivered this item before", -c["score"], c["code"]))
    preferred = await ctx.session.get(Supplier, item.preferred_supplier_id) if item.preferred_supplier_id else None
    return {
        "inventory_item_id": str(item.id),
        "sku": item.sku,
        "item_type": item.item_type,
        "unit_cost": item.unit_cost,
        "daily_usage": item.daily_usage,
        "max_agent_quantity": round(item.daily_usage * approvals.AGENT_PURCHASE_MAX_DAYS, 3),
        "preferred_supplier": {"supplier_id": str(preferred.id), "code": preferred.code, "status": preferred.status}
        if preferred
        else None,
        "candidates": candidates[: args.limit],
    }


async def propose_purchase_request(ctx: Ctx, args: PurchaseProposalArgs, run: RunContext) -> dict[str, Any]:
    row = await approvals.create_request(
        ctx,
        action_type="PURCHASE_REQUEST",
        payload={
            "supplier_id": str(args.supplier_id),
            "factory_id": str(args.factory_id),
            "lines": [line.model_dump(mode="json", exclude_none=True) for line in args.lines],
            "reason": args.reason,
        },
        justification=args.justification,
        incident_id=args.incident_id or run.incident_id,
        idempotency_key=run.idempotency_key("propose_purchase_request", args),
        agent=_origin(run),
        evidence=_evidence(run, args.evidence_refs),
    )
    if row.id not in run.approval_request_ids:
        run.approval_request_ids.append(row.id)
    return {**_proposal_result(row), "amount": float(row.amount) if row.amount is not None else None}


async def propose_inventory_adjustment(ctx: Ctx, args: AdjustmentProposalArgs, run: RunContext) -> dict[str, Any]:
    row = await approvals.create_request(
        ctx,
        action_type="INVENTORY_ADJUSTMENT",
        payload={
            "inventory_item_id": str(args.inventory_item_id),
            "quantity_delta": args.quantity_delta,
            "reason": args.reason,
        },
        justification=args.justification,
        incident_id=args.incident_id or run.incident_id,
        idempotency_key=run.idempotency_key("propose_inventory_adjustment", args),
        agent=_origin(run),
        evidence=_evidence(run, args.evidence_refs),
    )
    if row.id not in run.approval_request_ids:
        run.approval_request_ids.append(row.id)
    return _proposal_result(row)


TOOLS: list[ToolSpec] = [
    ToolSpec(
        "get_inventory",
        "Inventory items (one by id, or a filtered list) with available quantity, safety stock, usage and days of "
        "cover.",
        ("inventory_item:read",),
        InventoryArgs,
        get_inventory,
    ),
    ToolSpec(
        "get_inventory_at_risk",
        "Items projected below safety stock within the horizon, counting only reliable incoming orders; worst first.",
        ("inventory_item:read",),
        AtRiskArgs,
        get_inventory_at_risk,
    ),
    ToolSpec(
        "get_supplier_status",
        "A supplier's status, reliability and performance (open and delayed orders, lot defects in 90 days).",
        ("supplier:read",),
        SupplierArgs,
        get_supplier_status,
    ),
    ToolSpec(
        "get_purchase_orders",
        "Purchase orders (open by default) by supplier, factory or item, with lines and delivery dates.",
        ("purchase_order:read",),
        PurchaseOrdersArgs,
        get_purchase_orders,
    ),
    ToolSpec(
        "find_alternative_suppliers",
        "Suppliers in good standing that could source an item, qualified ones first, with lead time and "
        "reliability; also the most an agent may propose to buy.",
        ("inventory_item:read", "supplier:read"),
        AlternativesArgs,
        find_alternative_suppliers,
    ),
    ToolSpec(
        "propose_purchase_request",
        "Propose a purchase order. Creates a PENDING approval request (limits by amount and role apply); "
        "quantities at most three months of usage. Cite evidence_refs.",
        ("approval_request:create", "purchase_order:create"),
        PurchaseProposalArgs,
        propose_purchase_request,
        side_effect=True,
    ),
    ToolSpec(
        "propose_inventory_adjustment",
        "Propose correcting an item's stock (e.g. after a count or to write off a quarantined lot). Creates a "
        "PENDING approval request; large values need two approvers. Cite evidence_refs.",
        ("approval_request:create", "inventory_adjustment:create"),
        AdjustmentProposalArgs,
        propose_inventory_adjustment,
        side_effect=True,
    ),
]
