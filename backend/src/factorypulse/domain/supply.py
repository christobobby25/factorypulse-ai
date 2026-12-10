"""Supply chain and inventory (doc 05 §2.6): suppliers, purchase orders, stock, movements and stock-out risk.

* Suppliers are organization-wide; purchase orders, stock and movements are factory-scoped.
* Stock changes only through :func:`apply_movement`, which locks the item, writes the ledger row
  (``inventory_movements``) and the new quantity in one transaction, and refuses to go below zero.
* Purchase orders are created only by the executor from an approved ``PURCHASE_REQUEST``; stock adjustments only
  from an approved ``INVENTORY_ADJUSTMENT``. Receipts and issues come from the ERP feed (domain/integrations.py).
* :func:`items_at_risk` is the one stock-out rule, used by the API and by the correlator's supply rule: an item is
  at risk when what is available now, less expected usage over the horizon, plus *reliable* incoming deliveries
  in that horizon, falls below safety stock. Deliveries from DISRUPTED suppliers and DELAYED orders are not
  reliable.
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.authz.engine import org_path as authz_org_path
from factorypulse.bus.postgres import publish
from factorypulse.core.errors import ConflictError, NotFoundError, PreconditionFailedError
from factorypulse.db.models import (
    Factory,
    InventoryItem,
    InventoryMovement,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
)
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import (
    Page,
    conflict_from_integrity,
    like_pattern,
    make_page,
    paginate_by_id,
    require,
    scope_filter,
)
from factorypulse.domain.context import Ctx
from factorypulse.domain.maintenance import next_number
from factorypulse.domain.operations import Page as KeysetPage
from factorypulse.domain.operations import keyset_page, newest_first
from factorypulse.events.models import BusinessSignal, CloudEvent

SOURCE = "/factorypulse/supply"
SupplierStatus = Literal["ACTIVE", "AT_RISK", "DISRUPTED", "INACTIVE"]
OPEN_PO_STATUSES = ("APPROVED", "SENT", "PARTIALLY_RECEIVED", "DELAYED")
UNRELIABLE_SUPPLIER = ("DISRUPTED", "INACTIVE")
DEFAULT_HORIZON_DAYS = 14


class StockError(Exception):
    """A movement would take stock below zero (deterministic: retrying will not help)."""


# ------------------------------------------------------------------ schemas


class SupplierOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    code: str
    name: str
    country: str
    status: str
    on_time_delivery_rate: float
    quality_rating: float
    lead_time_days: int
    status_note: str | None = Field(description="Untrusted text (from the supplier or ERP), shown as given")
    version: int
    updated_at: datetime


class SupplierCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=2, max_length=20, pattern=r"^[A-Z0-9-]+$")
    name: str = Field(min_length=2, max_length=200)
    country: str = Field(pattern=r"^[A-Z]{2}$")
    lead_time_days: int = Field(ge=0, le=365)
    on_time_delivery_rate: float = Field(default=0.95, ge=0, le=1)
    quality_rating: float = Field(default=4.0, ge=0, le=5)


class SupplierUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=2, max_length=200)
    status: SupplierStatus | None = None
    status_note: str | None = Field(default=None, max_length=4000)
    lead_time_days: int | None = Field(default=None, ge=0, le=365)
    on_time_delivery_rate: float | None = Field(default=None, ge=0, le=1)
    quality_rating: float | None = Field(default=None, ge=0, le=5)


class SupplierPerformanceOut(BaseModel):
    supplier_id: uuid.UUID
    status: str
    on_time_delivery_rate: float
    quality_rating: float
    lead_time_days: int
    open_purchase_orders: int
    delayed_purchase_orders: int
    open_order_value: float
    lots_received_90d: int
    defect_units_on_lots_90d: int
    items_preferred: int


class PurchaseOrderLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    inventory_item_id: uuid.UUID
    quantity: float
    unit_price: float
    quantity_received: float


class PurchaseOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    po_number: str
    supplier_id: uuid.UUID
    factory_id: uuid.UUID
    approval_request_id: uuid.UUID | None
    status: str
    total_amount: float
    currency: str
    expected_delivery: date | None
    promised_delivery: date | None
    created_at: datetime


class PurchaseOrderDetailOut(PurchaseOrderOut):
    lines: list[PurchaseOrderLineOut]


class InventoryItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    factory_id: uuid.UUID
    sku: str
    description: str
    item_type: str
    unit: str
    unit_cost: float
    quantity_on_hand: float
    quantity_reserved: float
    reorder_point: float
    safety_stock: float
    daily_usage: float
    preferred_supplier_id: uuid.UUID | None
    version: int


class MovementOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    inventory_item_id: uuid.UUID
    lot_id: uuid.UUID | None
    movement_type: str
    quantity_delta: float
    quantity_after: float
    reference_type: str | None
    reference_id: uuid.UUID | None
    approval_request_id: uuid.UUID | None
    reason: str | None
    occurred_at: datetime


class AtRiskOut(BaseModel):
    inventory_item_id: uuid.UUID
    factory_id: uuid.UUID
    sku: str
    description: str
    item_type: str
    unit: str
    available: float
    safety_stock: float
    daily_usage: float
    days_of_cover: float | None = Field(description="available / daily usage; null when there is no usage")
    reliable_incoming: float = Field(description="Open PO quantity due within the horizon from reliable suppliers")
    unreliable_incoming: float = Field(description="Open PO quantity from disrupted suppliers or delayed orders")
    next_reliable_delivery: date | None
    projected: float = Field(description="available - usage over the horizon + reliable incoming")
    severity: Literal["MEDIUM", "HIGH", "CRITICAL"]
    preferred_supplier_id: uuid.UUID | None
    supplier_status: str | None


# ------------------------------------------------------------------ suppliers


async def _supplier(ctx: Ctx, supplier_id: uuid.UUID, *, for_update: bool = False) -> Supplier:
    stmt = select(Supplier).where(Supplier.id == supplier_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if row is None or not ctx.principal.can_see("supplier:read", row.scope_path):
        raise NotFoundError("Supplier not found")
    return row


async def list_suppliers(
    ctx: Ctx, *, status: str | None, q: str | None, cursor: str | None, limit: int
) -> Page[Supplier]:
    if not ctx.principal.has_anywhere("supplier:read"):
        return Page([], None)
    stmt = select(Supplier)
    if status:
        stmt = stmt.where(Supplier.status == status)
    if q:
        pattern = like_pattern(q)
        stmt = stmt.where(Supplier.name.ilike(pattern) | Supplier.code.ilike(pattern))
    rows = list((await ctx.session.execute(paginate_by_id(stmt, Supplier.id, cursor, limit))).scalars())
    return make_page(rows, limit, lambda r: r.id)


async def get_supplier(ctx: Ctx, supplier_id: uuid.UUID) -> Supplier:
    return await _supplier(ctx, supplier_id)


async def create_supplier(ctx: Ctx, data: SupplierCreate) -> Supplier:
    org_path = authz_org_path(ctx.org_id)
    await require(ctx, "supplier:create", org_path, "supplier", None)
    row = Supplier(
        organization_id=ctx.org_id,
        scope_path=org_path,
        created_by=ctx.principal.user_id,
        updated_by=ctx.principal.user_id,
        **data.model_dump(),
    )
    ctx.session.add(row)
    try:
        async with ctx.session.begin_nested():
            await ctx.session.flush()
    except IntegrityError as exc:  # duplicate code
        raise conflict_from_integrity(exc, "supplier") from exc
    await audit.record(ctx, "supplier.create", "supplier", row.id, details={"code": data.code})
    return row


async def update_supplier(ctx: Ctx, supplier_id: uuid.UUID, data: SupplierUpdate, if_match: int) -> Supplier:
    row = await _supplier(ctx, supplier_id, for_update=True)
    await require(ctx, "supplier:update", row.scope_path, "supplier", row.id)
    if row.version != if_match:
        raise PreconditionFailedError(f"Current version is {row.version}")
    return await apply_supplier_update(ctx, row, data, actor=ctx.principal.user_id)


async def apply_supplier_update(ctx: Ctx, row: Supplier, data: SupplierUpdate, *, actor: uuid.UUID | None) -> Supplier:
    changes = {
        k: {"from": getattr(row, k), "to": v}
        for k, v in data.model_dump(exclude_unset=True).items()
        if getattr(row, k) != v
    }
    if not changes:
        return row
    for k, change in changes.items():
        setattr(row, k, change["to"])
    row.version += 1
    row.updated_by = actor
    row.updated_at = datetime.now(UTC)
    await ctx.session.flush()
    await audit.record(
        ctx,
        "supplier.update",
        "supplier",
        row.id,
        details={k: v for k, v in changes.items() if k != "status_note"} | {"note_changed": "status_note" in changes},
    )
    if "status" in changes:
        await signal(ctx.session, ctx.org_id, "SUPPLIER_STATUS", row.id, None)
    return row


async def supplier_performance(ctx: Ctx, supplier_id: uuid.UUID) -> SupplierPerformanceOut:
    row = await _supplier(ctx, supplier_id)
    since = datetime.now(UTC) - timedelta(days=90)
    r = (
        await ctx.session.execute(
            text("""
            SELECT
              (SELECT count(*) FROM purchase_orders WHERE supplier_id = :s AND status = ANY(:open)) AS open_pos,
              (SELECT count(*) FROM purchase_orders WHERE supplier_id = :s AND status = 'DELAYED') AS delayed,
              (SELECT coalesce(sum(total_amount), 0) FROM purchase_orders
                 WHERE supplier_id = :s AND status = ANY(:open)) AS open_value,
              (SELECT count(*) FROM material_lots WHERE supplier_id = :s AND received_at >= :since) AS lots,
              (SELECT coalesce(sum(d.quantity), 0) FROM defects d JOIN material_lots ml ON ml.id = d.lot_id
                 WHERE ml.supplier_id = :s AND d.detected_at >= :since) AS defect_units,
              (SELECT count(*) FROM inventory_items WHERE preferred_supplier_id = :s) AS items
            """),
            {"s": row.id, "open": list(OPEN_PO_STATUSES), "since": since},
        )
    ).one()
    return SupplierPerformanceOut(
        supplier_id=row.id,
        status=row.status,
        on_time_delivery_rate=row.on_time_delivery_rate,
        quality_rating=row.quality_rating,
        lead_time_days=row.lead_time_days,
        open_purchase_orders=r.open_pos,
        delayed_purchase_orders=r.delayed,
        open_order_value=float(r.open_value),
        lots_received_90d=r.lots,
        defect_units_on_lots_90d=int(r.defect_units),
        items_preferred=r.items,
    )


# ------------------------------------------------------------------ purchase orders


async def list_purchase_orders(
    ctx: Ctx,
    *,
    status: str | None,
    supplier_id: uuid.UUID | None,
    factory_id: uuid.UUID | None,
    open_only: bool,
    cursor: str | None,
    limit: int,
) -> KeysetPage[PurchaseOrder]:
    stmt = select(PurchaseOrder)
    predicate = scope_filter(PurchaseOrder.scope_path, ctx.principal.allowed_paths("purchase_order:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    if status:
        stmt = stmt.where(PurchaseOrder.status == status)
    if open_only:
        stmt = stmt.where(PurchaseOrder.status.in_(OPEN_PO_STATUSES))
    if supplier_id:
        stmt = stmt.where(PurchaseOrder.supplier_id == supplier_id)
    if factory_id:
        stmt = stmt.where(PurchaseOrder.factory_id == factory_id)
    stmt = newest_first(stmt, PurchaseOrder.created_at, PurchaseOrder.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda r: (r.created_at, r.id))


async def get_purchase_order(ctx: Ctx, po_id: uuid.UUID) -> PurchaseOrderDetailOut:
    po = await ctx.session.get(PurchaseOrder, po_id)
    if po is None or not ctx.principal.has("purchase_order:read", po.scope_path):
        raise NotFoundError("Purchase order not found")
    lines = (
        await ctx.session.execute(select(PurchaseOrderLine).where(PurchaseOrderLine.purchase_order_id == po.id))
    ).scalars()
    return PurchaseOrderDetailOut(
        **PurchaseOrderOut.model_validate(po).model_dump(),
        lines=[PurchaseOrderLineOut.model_validate(line) for line in lines],
    )


# ------------------------------------------------------------------ inventory


async def _item(ctx: Ctx, item_id: uuid.UUID) -> InventoryItem:
    item = await ctx.session.get(InventoryItem, item_id)
    if item is None or not ctx.principal.has("inventory_item:read", item.scope_path):
        raise NotFoundError("Inventory item not found")
    return item


async def list_inventory(
    ctx: Ctx,
    *,
    factory_id: uuid.UUID | None,
    item_type: str | None,
    below_reorder_point: bool,
    q: str | None,
    cursor: str | None,
    limit: int,
) -> Page[InventoryItem]:
    stmt = select(InventoryItem)
    predicate = scope_filter(InventoryItem.scope_path, ctx.principal.allowed_paths("inventory_item:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    if factory_id:
        stmt = stmt.where(InventoryItem.factory_id == factory_id)
    if item_type:
        stmt = stmt.where(InventoryItem.item_type == item_type)
    if below_reorder_point:
        stmt = stmt.where(InventoryItem.quantity_on_hand <= InventoryItem.reorder_point)
    if q:
        pattern = like_pattern(q)
        stmt = stmt.where(InventoryItem.sku.ilike(pattern) | InventoryItem.description.ilike(pattern))
    rows = list((await ctx.session.execute(paginate_by_id(stmt, InventoryItem.id, cursor, limit))).scalars())
    return make_page(rows, limit, lambda r: r.id)


async def get_item(ctx: Ctx, item_id: uuid.UUID) -> InventoryItem:
    return await _item(ctx, item_id)


async def list_movements(ctx: Ctx, item_id: uuid.UUID, cursor: str | None, limit: int) -> KeysetPage[InventoryMovement]:
    item = await _item(ctx, item_id)
    stmt = select(InventoryMovement).where(InventoryMovement.inventory_item_id == item.id)
    stmt = newest_first(stmt, InventoryMovement.occurred_at, InventoryMovement.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda r: (r.occurred_at, r.id))


async def apply_movement(
    session: AsyncSession,
    *,
    item_id: uuid.UUID,
    movement_type: str,
    delta: float,
    lot_id: uuid.UUID | None = None,
    reference: tuple[str, uuid.UUID] | None = None,
    approval_request_id: uuid.UUID | None = None,
    reason: str | None = None,
    actor: uuid.UUID | None = None,
    occurred_at: datetime | None = None,
) -> InventoryMovement:
    """The only way stock changes: lock, check, update, and write the ledger row."""
    item = (
        await session.execute(
            select(InventoryItem)
            .where(InventoryItem.id == item_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if item is None:
        raise StockError("inventory item not found")
    after = round(item.quantity_on_hand + delta, 3)
    if after < 0:
        raise StockError(f"{item.sku}: only {item.quantity_on_hand:g} {item.unit} on hand, cannot apply {delta:g}")
    item.quantity_on_hand = after
    item.version += 1
    item.updated_at = datetime.now(UTC)
    movement = InventoryMovement(
        organization_id=item.organization_id,
        inventory_item_id=item.id,
        lot_id=lot_id,
        movement_type=movement_type,
        quantity_delta=delta,
        quantity_after=after,
        reference_type=reference[0] if reference else None,
        reference_id=reference[1] if reference else None,
        approval_request_id=approval_request_id,
        reason=reason,
        created_by=actor,
        occurred_at=occurred_at or datetime.now(UTC),
        scope_path=item.scope_path,
    )
    session.add(movement)
    await session.flush()
    await signal(session, item.organization_id, "INVENTORY", item.id, item.factory_id)
    return movement


async def signal(
    session: AsyncSession, org_id: uuid.UUID, kind: Any, entity_id: uuid.UUID, factory_id: uuid.UUID | None
) -> None:
    """Tell the correlator's supply rule that stock, a supplier or a purchase order changed."""
    await publish(
        session,
        "business-events",
        CloudEvent.wrap(
            BusinessSignal(kind=kind, entity_id=entity_id, factory_id=factory_id, occurred_at=datetime.now(UTC)),
            type="com.factorypulse.business.signal.v1",
            source=SOURCE,
            orgid=org_id,
            factoryid=factory_id,
            subject=f"{kind.lower()}/{entity_id}",
        ),
        key=f"factory:{factory_id}" if factory_id else f"supplier:{entity_id}",
    )


# ------------------------------------------------------------------ stock-out risk


@dataclass
class _Incoming:
    reliable: float = 0.0
    unreliable: float = 0.0
    next_reliable: date | None = None


async def items_at_risk(
    session: AsyncSession,
    *,
    factory_ids: list[uuid.UUID] | None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    today: date | None = None,
    scope_paths: list[str] | None = None,
) -> list[AtRiskOut]:
    """Stock-out risk per item (see module docstring). ``scope_paths``: restrict to these scopes (API callers)."""
    today = today or datetime.now(UTC).date()
    horizon_end = today + timedelta(days=horizon_days)
    stmt = select(InventoryItem, Supplier.status).outerjoin(
        Supplier, Supplier.id == InventoryItem.preferred_supplier_id
    )
    if factory_ids is not None:
        stmt = stmt.where(InventoryItem.factory_id.in_(factory_ids))
    predicate = scope_filter(InventoryItem.scope_path, scope_paths)
    if predicate is not None:
        stmt = stmt.where(predicate)
    rows = (await session.execute(stmt.where(InventoryItem.daily_usage > 0))).all()
    if not rows:
        return []
    incoming: dict[uuid.UUID, _Incoming] = {}
    open_lines = await session.execute(
        select(
            PurchaseOrderLine.inventory_item_id,
            PurchaseOrderLine.quantity - PurchaseOrderLine.quantity_received,
            PurchaseOrder.status,
            PurchaseOrder.expected_delivery,
            Supplier.status,
        )
        .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.purchase_order_id)
        .join(Supplier, Supplier.id == PurchaseOrder.supplier_id)
        .where(
            PurchaseOrderLine.inventory_item_id.in_([item.id for item, _ in rows]),
            PurchaseOrder.status.in_(OPEN_PO_STATUSES),
        )
    )
    for item_id, remaining, po_status, expected, supplier_status in open_lines.all():
        if remaining <= 0:
            continue
        acc = incoming.setdefault(item_id, _Incoming())
        reliable = po_status != "DELAYED" and supplier_status not in UNRELIABLE_SUPPLIER
        if reliable and expected is not None and expected <= horizon_end:
            acc.reliable += float(remaining)
            acc.next_reliable = expected if acc.next_reliable is None else min(acc.next_reliable, expected)
        else:
            acc.unreliable += float(remaining)
    out = []
    for item, supplier_status in rows:
        available = item.quantity_on_hand - item.quantity_reserved
        inc = incoming.get(item.id, _Incoming())
        projected = available - item.daily_usage * horizon_days + inc.reliable
        cover = available / item.daily_usage
        if projected >= item.safety_stock and available > item.safety_stock:
            continue
        # Severity: how soon the line stops if nothing reliable arrives first.
        arrives_in = (inc.next_reliable - today).days if inc.next_reliable else math.inf
        if available <= 0 or (cover < 2 and arrives_in > cover):
            severity: Literal["MEDIUM", "HIGH", "CRITICAL"] = "CRITICAL"
        elif cover < 5 and arrives_in > cover:
            severity = "HIGH"
        else:
            severity = "MEDIUM"
        out.append(
            AtRiskOut(
                inventory_item_id=item.id,
                factory_id=item.factory_id,
                sku=item.sku,
                description=item.description,
                item_type=item.item_type,
                unit=item.unit,
                available=round(available, 3),
                safety_stock=item.safety_stock,
                daily_usage=item.daily_usage,
                days_of_cover=round(cover, 1),
                reliable_incoming=round(inc.reliable, 3),
                unreliable_incoming=round(inc.unreliable, 3),
                next_reliable_delivery=inc.next_reliable,
                projected=round(projected, 3),
                severity=severity,
                preferred_supplier_id=item.preferred_supplier_id,
                supplier_status=supplier_status,
            )
        )
    order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2}
    return sorted(out, key=lambda r: (order[r.severity], r.days_of_cover or 0, r.sku))


async def list_at_risk(ctx: Ctx, *, factory_id: uuid.UUID | None, horizon_days: int) -> list[AtRiskOut]:
    paths = ctx.principal.allowed_paths("inventory_item:read")
    if paths == []:
        return []
    factory_ids = None
    if factory_id is not None:
        factory: Factory = await load_asset(ctx, KINDS["factory"], factory_id)
        factory_ids = [factory.id]
    return await items_at_risk(ctx.session, factory_ids=factory_ids, horizon_days=horizon_days, scope_paths=paths)


# ------------------------------------------------------------------ executor handlers


async def _system_audit(
    session: AsyncSession, org: uuid.UUID, action: str, rtype: str, rid: uuid.UUID, **d: Any
) -> None:
    await session.execute(
        text("""INSERT INTO audit_events (organization_id, actor_type, action, resource_type, resource_id, outcome,
                    details) VALUES (:org, 'SYSTEM', :action, :rtype, :rid, 'SUCCESS', CAST(:details AS jsonb))"""),
        {"org": org, "action": action, "rtype": rtype, "rid": rid, "details": json.dumps(d, default=str)},
    )


async def execute_purchase(session: AsyncSession, req: Any, payload: Any) -> dict[str, str]:
    """Approved ``PURCHASE_REQUEST`` → purchase order (status APPROVED) with its lines."""
    supplier = await session.get(Supplier, payload.supplier_id)
    if supplier is None:
        raise StockError("supplier not found")
    if supplier.status in UNRELIABLE_SUPPLIER:
        raise StockError(f"supplier {supplier.code} is {supplier.status}")
    items = {
        i.id: i
        for i in (
            await session.execute(
                select(InventoryItem).where(InventoryItem.id.in_([line.inventory_item_id for line in payload.lines]))
            )
        ).scalars()
    }
    factory = await session.get(Factory, payload.factory_id)
    if factory is None or len(items) != len(payload.lines):
        raise StockError("factory or inventory item no longer exists")
    n = await next_number(session, req.organization_id, "purchase_order")
    expected = datetime.now(UTC).date() + timedelta(days=supplier.lead_time_days)
    po = PurchaseOrder(
        organization_id=req.organization_id,
        po_number=f"PO-{n:06d}",
        supplier_id=supplier.id,
        factory_id=factory.id,
        approval_request_id=req.id,
        status="APPROVED",
        total_amount=0,
        expected_delivery=expected,
        promised_delivery=expected,
        scope_path=factory.scope_path,
    )
    session.add(po)
    await session.flush()
    total = 0.0
    for line in payload.lines:
        price = line.unit_price if line.unit_price is not None else items[line.inventory_item_id].unit_cost
        total += line.quantity * price
        session.add(
            PurchaseOrderLine(
                organization_id=req.organization_id,
                purchase_order_id=po.id,
                inventory_item_id=line.inventory_item_id,
                quantity=line.quantity,
                unit_price=price,
                scope_path=factory.scope_path,
            )
        )
    po.total_amount = round(total, 2)
    await session.flush()
    await _system_audit(
        session,
        req.organization_id,
        "purchase_order.create",
        "purchase_order",
        po.id,
        po_number=po.po_number,
        total=po.total_amount,
        approval_request_id=req.id,
    )
    await signal(session, req.organization_id, "PURCHASE_ORDER", po.id, factory.id)
    return {"type": "purchase_order", "id": str(po.id), "number": po.po_number}


async def execute_adjustment(session: AsyncSession, req: Any, payload: Any) -> dict[str, str]:
    """Approved ``INVENTORY_ADJUSTMENT`` → ledger movement; fails (deterministically) if stock would go negative."""
    movement = await apply_movement(
        session,
        item_id=payload.inventory_item_id,
        movement_type="ADJUSTMENT",
        delta=payload.quantity_delta,
        approval_request_id=req.id,
        reason=payload.reason,
    )
    await _system_audit(
        session,
        req.organization_id,
        "inventory.adjust",
        "inventory_item",
        payload.inventory_item_id,
        delta=payload.quantity_delta,
        after=movement.quantity_after,
        approval_request_id=req.id,
    )
    return {"type": "inventory_movement", "id": str(movement.id)}


def ensure_open(po: PurchaseOrder) -> None:
    if po.status not in OPEN_PO_STATUSES:
        raise ConflictError(f"Purchase order {po.po_number} is {po.status}")
