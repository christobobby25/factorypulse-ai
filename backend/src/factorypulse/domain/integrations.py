"""ERP/MES integration feed (``POST /integrations/erp/events``, doc 05 §2.6).

External systems speak in business keys (supplier code, PO number, factory and line codes, SKU, lot number), so
events are resolved to ids here, inside the caller's tenant, and then handled by the same domain functions people
use: stock moves only through ``supply.apply_movement``, inspections through ``quality.record_inspection``.

* Authorization: ``integration:execute`` (service role ``erp_integration``, doc 03 note 15). Nothing else.
* Idempotency: one row per ``(source, event_id)`` in ``integration_events``. A replay returns the stored result and
  changes nothing, so a feed may retry freely.
* Free text (supplier notes, inspection and defect notes) is stored as untrusted text.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import Select, cast, select
from sqlalchemy.exc import IntegrityError

from factorypulse.authz.engine import org_path
from factorypulse.core.errors import ConflictError, NotFoundError, ValidationProblem
from factorypulse.db.models import (
    BatchMaterialLot,
    Factory,
    IntegrationEvent,
    InventoryItem,
    Ltree,
    Machine,
    MaterialLot,
    ProductionBatch,
    ProductionLine,
    ProductionOrder,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
)
from factorypulse.domain import audit
from factorypulse.domain.common import require
from factorypulse.domain.context import Ctx
from factorypulse.domain.production import order_signal
from factorypulse.domain.quality import DefectIn, InspectionCreate, record_inspection
from factorypulse.domain.supply import (
    OPEN_PO_STATUSES,
    StockError,
    SupplierStatus,
    SupplierUpdate,
    apply_movement,
    apply_supplier_update,
    signal,
)

Code = Annotated[str, Field(min_length=1, max_length=40)]


# ------------------------------------------------------------------ event payloads


class SupplierStatusChanged(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["supplier.status_changed"]
    supplier_code: Code
    status: SupplierStatus
    note: str | None = Field(default=None, max_length=4000)
    on_time_delivery_rate: float | None = Field(default=None, ge=0, le=1)
    lead_time_days: int | None = Field(default=None, ge=0, le=365)


class PurchaseOrderSent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["purchase_order.sent"]
    po_number: Code


class PurchaseOrderDelayed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["purchase_order.delayed"]
    po_number: Code
    expected_delivery: date


class ReceiptLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: Code
    quantity: float = Field(gt=0, le=10_000_000)
    lot_number: Code


class PurchaseOrderReceived(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["purchase_order.received"]
    po_number: Code
    received_at: datetime | None = None
    lines: list[ReceiptLine] = Field(min_length=1, max_length=100)


class InventoryIssued(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["inventory.issued"]
    factory_code: Code
    sku: Code
    quantity: float = Field(gt=0, le=10_000_000)
    movement_type: Literal["ISSUE", "SCRAP"] = "ISSUE"
    reason: str | None = Field(default=None, max_length=1000)


class MaterialUse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: Code
    lot_number: Code
    quantity: float = Field(gt=0, le=10_000_000)


class BatchCompleted(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["batch.completed"]
    factory_code: Code
    line_code: Code
    order_number: Code
    batch_number: Code
    started_at: datetime
    ended_at: datetime
    units_produced: int = Field(ge=0, le=10_000_000)
    units_scrapped: int = Field(ge=0, le=10_000_000)
    materials: list[MaterialUse] = Field(default_factory=list, max_length=50)


class FeedDefect(BaseModel):
    model_config = ConfigDict(extra="forbid")
    defect_code: str = Field(min_length=1, max_length=20, pattern=r"^[A-Z0-9][A-Z0-9_-]*$")
    category: Literal["DIMENSIONAL", "SURFACE", "MATERIAL", "ASSEMBLY", "FUNCTIONAL"]
    severity: Literal["MINOR", "MAJOR", "CRITICAL"]
    quantity: int = Field(gt=0, le=1_000_000)
    asset_tag: Code | None = None
    sku: Code | None = None
    lot_number: Code | None = None
    notes: str | None = Field(default=None, max_length=4000)


class InspectionRecorded(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["inspection.recorded"]
    batch_number: Code
    inspection_type: Literal["IN_PROCESS", "FINAL", "INCOMING"] = "IN_PROCESS"
    sample_size: int = Field(gt=0, le=1_000_000)
    defective_units: int = Field(ge=0)
    result: Literal["PASS", "FAIL", "CONDITIONAL"]
    inspected_at: datetime
    notes: str | None = Field(default=None, max_length=4000)
    defects: list[FeedDefect] = Field(default_factory=list, max_length=100)


EventData = Annotated[
    SupplierStatusChanged
    | PurchaseOrderSent
    | PurchaseOrderDelayed
    | PurchaseOrderReceived
    | InventoryIssued
    | BatchCompleted
    | InspectionRecorded,
    Field(discriminator="type"),
]
_EVENT = TypeAdapter(EventData)
ERP_TYPES = {
    "supplier.status_changed",
    "purchase_order.sent",
    "purchase_order.delayed",
    "purchase_order.received",
    "inventory.issued",
}


class IntegrationEventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["ERP", "MES"]
    event_id: str = Field(min_length=1, max_length=100, description="Unique per source; replays are no-ops")
    data: dict[str, Any] = Field(description="One of the event payloads, discriminated by `type`")


class IntegrationResultOut(BaseModel):
    id: uuid.UUID
    source: str
    event_id: str
    event_type: str
    replayed: bool
    result: dict[str, Any]


# ------------------------------------------------------------------ resolution helpers


async def _one[T](ctx: Ctx, stmt: Select[T], what: str) -> T:
    row = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"{what} not found")
    return row


async def _factory(ctx: Ctx, code: str) -> Factory:
    return await _one(ctx, select(Factory).where(Factory.code == code), f"Factory {code}")


async def _item(ctx: Ctx, factory_id: uuid.UUID, sku: str) -> InventoryItem:
    stmt = select(InventoryItem).where(InventoryItem.factory_id == factory_id, InventoryItem.sku == sku)
    return await _one(ctx, stmt, f"Item {sku}")


async def _po(ctx: Ctx, po_number: str, *, lock: bool = True) -> PurchaseOrder:
    stmt = select(PurchaseOrder).where(PurchaseOrder.po_number == po_number)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return await _one(ctx, stmt, f"Purchase order {po_number}")


def _open(po: PurchaseOrder) -> None:
    if po.status not in OPEN_PO_STATUSES:
        raise ConflictError(f"Purchase order {po.po_number} is {po.status}")


async def _lot(ctx: Ctx, item: InventoryItem, lot_number: str) -> MaterialLot:
    stmt = select(MaterialLot).where(MaterialLot.inventory_item_id == item.id, MaterialLot.lot_number == lot_number)
    return await _one(ctx, stmt, f"Lot {lot_number} of {item.sku}")


# ------------------------------------------------------------------ handlers


async def _supplier_status(ctx: Ctx, e: SupplierStatusChanged) -> dict[str, Any]:
    stmt = select(Supplier).where(Supplier.code == e.supplier_code).with_for_update()
    supplier: Supplier = await _one(ctx, stmt, f"Supplier {e.supplier_code}")
    update = SupplierUpdate(
        status=e.status,
        **{
            k: v
            for k, v in (
                ("status_note", e.note),
                ("on_time_delivery_rate", e.on_time_delivery_rate),
                ("lead_time_days", e.lead_time_days),
            )
            if v is not None
        },
    )
    await apply_supplier_update(ctx, supplier, update, actor=ctx.principal.user_id)
    return {"supplier_id": str(supplier.id), "status": supplier.status}


async def _po_sent(ctx: Ctx, e: PurchaseOrderSent) -> dict[str, Any]:
    po = await _po(ctx, e.po_number)
    if po.status != "APPROVED":
        raise ConflictError(f"Purchase order {po.po_number} is {po.status}")
    po.status = "SENT"
    po.version += 1
    await ctx.session.flush()
    await audit.record(ctx, "purchase_order.send", "purchase_order", po.id)
    return {"purchase_order_id": str(po.id), "status": po.status}


async def _po_delayed(ctx: Ctx, e: PurchaseOrderDelayed) -> dict[str, Any]:
    po = await _po(ctx, e.po_number)
    _open(po)
    before = po.expected_delivery
    po.status = "DELAYED"
    po.expected_delivery = e.expected_delivery
    po.version += 1
    await ctx.session.flush()
    await audit.record(
        ctx,
        "purchase_order.delay",
        "purchase_order",
        po.id,
        details={"expected_delivery": {"from": str(before), "to": str(e.expected_delivery)}},
    )
    await signal(ctx.session, ctx.org_id, "PURCHASE_ORDER", po.id, po.factory_id)
    return {"purchase_order_id": str(po.id), "status": po.status}


async def _po_received(ctx: Ctx, e: PurchaseOrderReceived) -> dict[str, Any]:
    po = await _po(ctx, e.po_number)
    _open(po)
    at = e.received_at or datetime.now(UTC)
    lines = {
        line.inventory_item_id: line
        for line in (
            await ctx.session.execute(select(PurchaseOrderLine).where(PurchaseOrderLine.purchase_order_id == po.id))
        ).scalars()
    }
    lots = []
    for r in e.lines:
        item = await _item(ctx, po.factory_id, r.sku)
        line = lines.get(item.id)
        if line is None:
            raise ValidationProblem(f"{r.sku} is not on {po.po_number}")
        lot = MaterialLot(
            organization_id=ctx.org_id,
            inventory_item_id=item.id,
            supplier_id=po.supplier_id,
            lot_number=r.lot_number,
            received_at=at,
            quantity_received=r.quantity,
            scope_path=item.scope_path,
        )
        ctx.session.add(lot)
        try:
            async with ctx.session.begin_nested():
                await ctx.session.flush()
        except IntegrityError as exc:
            raise ConflictError(f"Lot {r.lot_number} of {r.sku} was already received") from exc
        await apply_movement(
            ctx.session,
            item_id=item.id,
            movement_type="RECEIPT",
            delta=r.quantity,
            lot_id=lot.id,
            reference=("purchase_order", po.id),
            actor=ctx.principal.user_id,
            occurred_at=at,
        )
        line.quantity_received = round(line.quantity_received + r.quantity, 3)
        lots.append(str(lot.id))
    complete = all(line.quantity_received >= line.quantity for line in lines.values())
    po.status = "RECEIVED" if complete else "PARTIALLY_RECEIVED"
    po.version += 1
    await ctx.session.flush()
    await audit.record(ctx, "purchase_order.receive", "purchase_order", po.id, details={"lots": len(lots)})
    return {"purchase_order_id": str(po.id), "status": po.status, "lot_ids": lots}


async def _issued(ctx: Ctx, e: InventoryIssued) -> dict[str, Any]:
    factory = await _factory(ctx, e.factory_code)
    item = await _item(ctx, factory.id, e.sku)
    movement = await apply_movement(
        ctx.session,
        item_id=item.id,
        movement_type=e.movement_type,
        delta=-e.quantity,
        reason=e.reason,
        actor=ctx.principal.user_id,
    )
    return {
        "inventory_item_id": str(item.id),
        "movement_id": str(movement.id),
        "quantity_after": movement.quantity_after,
    }


async def _batch_completed(ctx: Ctx, e: BatchCompleted) -> dict[str, Any]:
    if e.ended_at <= e.started_at:
        raise ValidationProblem("ended_at must be after started_at")
    if e.units_scrapped > e.units_produced:
        raise ValidationProblem("units_scrapped cannot exceed units_produced")
    factory = await _factory(ctx, e.factory_code)
    line: ProductionLine = await _one(
        ctx,
        select(ProductionLine).where(
            ProductionLine.code == e.line_code, ProductionLine.scope_path.op("<@")(factory.scope_path)
        ),
        f"Line {e.factory_code}/{e.line_code}",
    )
    order: ProductionOrder = await _one(
        ctx,
        select(ProductionOrder).where(ProductionOrder.order_number == e.order_number).with_for_update(),
        f"Production order {e.order_number}",
    )
    if order.line_id != line.id:
        raise ValidationProblem(f"{e.order_number} is not planned on {e.line_code}")
    if order.status in ("COMPLETED", "CANCELLED"):
        raise ConflictError(f"Production order {order.order_number} is {order.status}")
    batch = ProductionBatch(
        organization_id=ctx.org_id,
        production_order_id=order.id,
        line_id=line.id,
        batch_number=e.batch_number,
        started_at=e.started_at,
        ended_at=e.ended_at,
        units_produced=e.units_produced,
        units_scrapped=e.units_scrapped,
        scope_path=line.scope_path,
    )
    ctx.session.add(batch)
    try:
        async with ctx.session.begin_nested():
            await ctx.session.flush()
    except IntegrityError as exc:
        raise ConflictError(f"Batch {e.batch_number} already exists") from exc
    for m in e.materials:
        item = await _item(ctx, factory.id, m.sku)
        lot = await _lot(ctx, item, m.lot_number)
        ctx.session.add(
            BatchMaterialLot(organization_id=ctx.org_id, batch_id=batch.id, lot_id=lot.id, quantity=m.quantity)
        )
        await apply_movement(
            ctx.session,
            item_id=item.id,
            movement_type="ISSUE",
            delta=-m.quantity,
            lot_id=lot.id,
            reference=("production_batch", batch.id),
            actor=ctx.principal.user_id,
            occurred_at=e.ended_at,
        )
    order.quantity_completed += e.units_produced - e.units_scrapped
    if order.status in ("PLANNED", "RELEASED"):
        order.status = "IN_PROGRESS"
    order.version += 1
    await ctx.session.flush()
    await order_signal(ctx.session, order, e.ended_at)
    return {"batch_id": str(batch.id), "order_status": order.status}


async def _inspection(ctx: Ctx, e: InspectionRecorded) -> dict[str, Any]:
    batch: ProductionBatch = await _one(
        ctx, select(ProductionBatch).where(ProductionBatch.batch_number == e.batch_number), f"Batch {e.batch_number}"
    )
    factory_path = cast(".".join(str(batch.scope_path).split(".")[:2]), Ltree())
    defects = []
    for d in e.defects:
        machine_id = lot_id = None
        if d.asset_tag:
            machine: Machine = await _one(
                ctx, select(Machine).where(Machine.asset_tag == d.asset_tag), f"Machine {d.asset_tag}"
            )
            machine_id = machine.id
        if d.lot_number:
            if not d.sku:
                raise ValidationProblem("A defect naming a lot must also name its sku")
            lot_id = (
                await ctx.session.execute(
                    select(MaterialLot.id)
                    .join(InventoryItem, InventoryItem.id == MaterialLot.inventory_item_id)
                    .where(
                        MaterialLot.lot_number == d.lot_number,
                        InventoryItem.sku == d.sku,
                        InventoryItem.scope_path.op("<@")(factory_path),
                    )
                )
            ).scalar_one_or_none()
            if lot_id is None:
                raise NotFoundError(f"Lot {d.lot_number} of {d.sku} not found")
        defects.append(
            DefectIn(
                defect_code=d.defect_code,
                category=d.category,
                severity=d.severity,
                quantity=d.quantity,
                machine_id=machine_id,
                lot_id=lot_id,
                notes=d.notes,
            )
        )
    row = await record_inspection(
        ctx,
        InspectionCreate(
            batch_id=batch.id,
            inspection_type=e.inspection_type,
            sample_size=e.sample_size,
            defective_units=e.defective_units,
            result=e.result,
            inspected_at=e.inspected_at,
            notes=e.notes,
            defects=defects,
        ),
        feed=True,
    )
    return {"inspection_id": str(row.id)}


HANDLERS: dict[str, Any] = {
    "supplier.status_changed": _supplier_status,
    "purchase_order.sent": _po_sent,
    "purchase_order.delayed": _po_delayed,
    "purchase_order.received": _po_received,
    "inventory.issued": _issued,
    "batch.completed": _batch_completed,
    "inspection.recorded": _inspection,
}


async def ingest(ctx: Ctx, data: IntegrationEventIn) -> IntegrationResultOut:
    await require(ctx, "integration:execute", org_path(ctx.org_id), "integration_event", None)
    try:
        event = _EVENT.validate_python(data.data)
    except ValidationError as exc:
        errors = [{"loc": ["data", *e["loc"]], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        raise ValidationProblem("Invalid event", errors=errors) from exc
    if (data.source == "ERP") != (event.type in ERP_TYPES):
        raise ValidationProblem(f"{event.type} events come from the {'ERP' if event.type in ERP_TYPES else 'MES'}")
    existing = (
        await ctx.session.execute(
            select(IntegrationEvent).where(
                IntegrationEvent.source == data.source, IntegrationEvent.external_id == data.event_id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.event_type != event.type:
            raise ConflictError(f"Event {data.event_id} was already received with type {existing.event_type}")
        return IntegrationResultOut(
            id=existing.id,
            source=existing.source,
            event_id=existing.external_id,
            event_type=existing.event_type,
            replayed=True,
            result=existing.result or {},
        )
    try:
        result = await HANDLERS[event.type](ctx, event)
    except StockError as exc:
        raise ConflictError(str(exc)) from exc
    row = IntegrationEvent(
        organization_id=ctx.org_id,
        source=data.source,
        external_id=data.event_id,
        event_type=event.type,
        payload=data.data,
        result=result,
    )
    ctx.session.add(row)
    await ctx.session.flush()
    return IntegrationResultOut(
        id=row.id, source=row.source, event_id=row.external_id, event_type=row.event_type, replayed=False, result=result
    )
