"""Business scenarios (M5): ERP/MES event streams with ground truth, and their evaluation.

Telemetry scenarios (``scenarios.py``) test the detectors; these test the business rules. A run replays a
deterministic stream of feed events (``POST /integrations/erp/events`` payloads) over a few simulated hours:

* **Baseline** on every line and item: hourly final inspections at about 1 % defects, and hourly material issues
  at each item's daily usage / 24. A good rule set raises nothing on the baseline.
* ``production_defects``: one line's inspections jump to about 28 % defective, mostly one defect code on one
  raw-material lot from one machine. Expected: a QUALITY incident on that line naming that lot (and supplier).
* ``supplier_disruption``: demand pulls one item down to under five days of cover, which its open purchase order
  still covers; then its supplier is DISRUPTED and the order DELAYED. Expected: a SUPPLY incident at that factory
  listing the item as HIGH or CRITICAL.
* ``material_shortage``: a large issue drains another item to 1.5 days of cover, before any delivery is due.
  Expected: a SUPPLY incident at that factory listing the item as CRITICAL.
* ``schedule_slip`` (M9): one line's hourly batches drop to about a fifth of the pace its order was planned at,
  so the orders queued on it would finish long after they are due. Expected: a PRODUCTION incident on that line
  naming its orders at risk (which ones depends on their due dates: often the order released after the one in
  progress, which inherits the whole delay).

The baseline also completes one batch per hour on every line's order in progress, at the planned pace, so the
schedule rule is tested for false positives on healthy lines.

``evaluate`` runs the stream in process (the integration domain service as the tenant's ``erp_integration``
identity, then the correlator's business rules after each 10-minute tick) and scores recall, precision and
detection delay in simulated time. It writes to the database it runs against (stock moves, a supplier is
disrupted): use a dev or test database, and reseed (``make reseed``) before evaluating again.
"""

from __future__ import annotations

import random
import statistics
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import Connection, text

TICK = timedelta(minutes=10)
BASELINE_DEFECT_RATE = 0.01
SPIKE_DEFECT_RATE = (0.24, 0.32)
SAMPLE = 80
SLIP_PACE = (0.15, 0.25)  # share of the planned pace on the slipping line


class BusinessKind(StrEnum):
    PRODUCTION_DEFECTS = "production_defects"
    SUPPLIER_DISRUPTION = "supplier_disruption"
    MATERIAL_SHORTAGE = "material_shortage"
    SCHEDULE_SLIP = "schedule_slip"


BUSINESS_PRESETS: dict[str, list[BusinessKind]] = {
    "business_healthy": [],
    "production_defects": [BusinessKind.PRODUCTION_DEFECTS],
    "supplier_disruption": [BusinessKind.SUPPLIER_DISRUPTION],
    "material_shortage": [BusinessKind.MATERIAL_SHORTAGE],
    "schedule_slip": [BusinessKind.SCHEDULE_SLIP],
    "business_mixed": list(BusinessKind),
}


@dataclass(frozen=True)
class FeedEvent:
    at: datetime
    source: str  # ERP | MES
    event_id: str
    data: dict[str, Any]

    def body(self) -> dict[str, Any]:
        return {"source": self.source, "event_id": self.event_id, "data": self.data}


@dataclass(frozen=True)
class BusinessLabel:
    kind: str
    category: str  # QUALITY | SUPPLY | PRODUCTION
    factory_id: uuid.UUID
    line_id: uuid.UUID | None
    entity: str  # lot number (QUALITY), SKU (SUPPLY) or order number (PRODUCTION) the incident must name
    onset: datetime
    supplier_code: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "category": self.category,
            "factory_id": str(self.factory_id),
            "line_id": str(self.line_id) if self.line_id else None,
            "entity": self.entity,
            "supplier_code": self.supplier_code,
            "onset": self.onset.isoformat(),
        }


# ------------------------------------------------------------------ the tenant's current state


@dataclass(frozen=True)
class LineInfo:
    id: uuid.UUID
    factory_id: uuid.UUID
    factory_code: str
    batch_number: str
    lot_sku: str
    lot_number: str
    supplier_code: str
    asset_tags: list[str]
    line_code: str = ""
    order_number: str = ""  # the order in progress
    pace_per_hour: float = 0.0  # its planned quantity over its planned duration


@dataclass(frozen=True)
class ItemInfo:
    factory_id: uuid.UUID
    factory_code: str
    sku: str
    item_type: str
    available: float
    daily_usage: float
    supplier_code: str
    open_po: str | None  # the reliable open purchase order (number), if any


@dataclass
class World:
    org_id: uuid.UUID
    org_slug: str
    integration_oid: uuid.UUID
    integration_email: str
    lines: list[LineInfo]
    items: list[ItemInfo]


def load_world(conn: Connection, org_slug: str) -> World:
    """Read what the feed refers to (owner connection). Needs the M5 seed: running batches, lots, items, POs."""
    org = conn.execute(text("SELECT id FROM organizations WHERE slug = :s"), {"s": org_slug}).scalar_one()
    oid, email = conn.execute(
        text("""SELECT u.entra_object_id, u.email FROM users u JOIN role_assignments r ON r.user_id = u.id
                WHERE u.organization_id = :o AND r.role_key = 'erp_integration' ORDER BY u.email LIMIT 1"""),
        {"o": org},
    ).one()
    lines = []
    rows = conn.execute(
        text("""
        SELECT DISTINCT ON (l.id) l.id, f.id AS factory_id, f.code AS factory_code, b.batch_number,
               i.sku, ml.lot_number, s.code AS supplier_code, l.code AS line_code, o.order_number,
               o.quantity_planned / greatest(extract(epoch FROM o.planned_end - o.planned_start) / 3600, 1)
                 AS pace_per_hour
        FROM production_lines l
        JOIN departments d ON d.id = l.department_id JOIN factories f ON f.id = d.factory_id
        JOIN production_orders o ON o.line_id = l.id AND o.status = 'IN_PROGRESS'
        JOIN production_batches b ON b.production_order_id = o.id
        JOIN batch_material_lots u ON u.batch_id = b.id
        JOIN material_lots ml ON ml.id = u.lot_id
        JOIN inventory_items i ON i.id = ml.inventory_item_id AND i.item_type = 'RAW_MATERIAL'
        JOIN suppliers s ON s.id = ml.supplier_id
        WHERE l.organization_id = :o AND l.archived_at IS NULL
        ORDER BY l.id, b.ended_at IS NULL DESC, b.started_at DESC
    """),
        {"o": org},
    ).all()
    for r in sorted(rows, key=lambda r: (r.factory_code, str(r.id))):
        tags = list(
            conn.execute(
                text(
                    "SELECT asset_tag FROM machines WHERE line_id = :l AND archived_at IS NULL ORDER BY line_position"
                ),
                {"l": r.id},
            ).scalars()
        )
        lines.append(
            LineInfo(
                r.id,
                r.factory_id,
                r.factory_code,
                r.batch_number,
                r.sku,
                r.lot_number,
                r.supplier_code,
                tags,
                r.line_code,
                r.order_number,
                float(r.pace_per_hour),
            )
        )
    items = [
        ItemInfo(
            r.factory_id,
            r.factory_code,
            r.sku,
            r.item_type,
            float(r.available),
            float(r.daily_usage),
            r.supplier_code,
            r.po_number,
        )
        for r in conn.execute(
            text("""
            SELECT i.factory_id, f.code AS factory_code, i.sku, i.item_type,
                   i.quantity_on_hand - i.quantity_reserved AS available, i.daily_usage, s.code AS supplier_code,
                   (SELECT p.po_number FROM purchase_orders p
                    JOIN purchase_order_lines pl ON pl.purchase_order_id = p.id
                    WHERE pl.inventory_item_id = i.id AND p.status IN ('APPROVED', 'SENT', 'PARTIALLY_RECEIVED')
                    ORDER BY p.expected_delivery LIMIT 1) AS po_number
            FROM inventory_items i JOIN factories f ON f.id = i.factory_id
            JOIN suppliers s ON s.id = i.preferred_supplier_id
            WHERE i.organization_id = :o AND i.daily_usage > 0
            ORDER BY f.code, i.sku
        """),
            {"o": org},
        ).all()
    ]
    return World(org, org_slug, oid, email, lines, items)


# ------------------------------------------------------------------ generation


def generate(
    world: World, kinds: list[BusinessKind], *, seed: int, start: datetime, hours: int
) -> tuple[list[FeedEvent], list[BusinessLabel]]:
    """Deterministic event stream and labels. ``start`` should be ``hours`` in the past: the feed refuses
    inspection times in the future."""
    rng = random.Random(seed)  # noqa: S311 - simulation, not security
    events: list[FeedEvent] = []
    labels: list[BusinessLabel] = []
    run = f"sim{seed}-{start:%Y%m%d%H%M}"
    counter = iter(range(1_000_000))

    def add(at: datetime, source: str, data: dict[str, Any]) -> None:
        events.append(FeedEvent(at, source, f"{run}-{next(counter):06d}", data))

    end = start + timedelta(hours=hours)
    onset = start + timedelta(hours=1)
    spike_line = rng.choice(world.lines) if BusinessKind.PRODUCTION_DEFECTS in kinds else None
    consumable = [i for i in world.items if i.item_type in ("RAW_MATERIAL", "COMPONENT")]
    disrupted = shortage = None
    if BusinessKind.SUPPLIER_DISRUPTION in kinds:
        # A supplier whose item is covered by an open order now: the disruption is what puts it at risk.
        disrupted = rng.choice([i for i in consumable if i.open_po])
    if BusinessKind.MATERIAL_SHORTAGE in kinds:
        shortage = rng.choice([i for i in consumable if i is not disrupted and i.sku != getattr(disrupted, "sku", "")])
    slow_line = None
    if BusinessKind.SCHEDULE_SLIP in kinds:
        slow_line = rng.choice([ln for ln in world.lines if ln is not spike_line])
    batch_no = iter(range(1, 10_000))

    # Baseline: hourly inspections per line and hourly issues per consumed item.
    t = start
    while t < end:
        for line in world.lines:
            if line is spike_line and onset <= t:
                continue  # replaced by the spike below
            bad = sum(rng.random() < BASELINE_DEFECT_RATE for _ in range(SAMPLE))
            add(t + timedelta(minutes=5), "MES", _inspection(line, t + timedelta(minutes=5), bad, rng, spike=False))
            # One batch an hour on the order in progress: at the planned pace, or slower on the slipping line.
            pace = line.pace_per_hour
            if line is slow_line and onset <= t:
                pace *= rng.uniform(*SLIP_PACE)
            else:
                pace *= rng.uniform(0.97, 1.05)
            produced = max(round(pace), 0)
            add(
                t + timedelta(hours=1),
                "MES",
                {
                    "type": "batch.completed",
                    "factory_code": line.factory_code,
                    "line_code": line.line_code,
                    "order_number": line.order_number,
                    "batch_number": f"{run}-B{next(batch_no):04d}",
                    "started_at": t.isoformat(),
                    "ended_at": (t + timedelta(hours=1)).isoformat(),
                    "units_produced": produced,
                    "units_scrapped": min(rng.randint(0, 2), produced),
                },
            )
        for item in consumable:
            if item is shortage and t >= onset + timedelta(hours=1):
                continue
            add(
                t + timedelta(minutes=15),
                "ERP",
                {
                    "type": "inventory.issued",
                    "factory_code": item.factory_code,
                    "sku": item.sku,
                    "quantity": round(item.daily_usage / 24, 3),
                },
            )
        t += timedelta(hours=1)

    def stock_at(item: ItemInfo, at: datetime) -> float:
        issued_hours = sum(
            1
            for e in events
            if e.at < at
            and e.data.get("sku") == item.sku
            and e.data.get("factory_code") == item.factory_code
            and e.data["type"] == "inventory.issued"
        )
        return item.available - issued_hours * item.daily_usage / 24

    if spike_line is not None:
        t = onset
        while t < min(end, onset + timedelta(hours=3)):
            rate = rng.uniform(*SPIKE_DEFECT_RATE)
            bad = round(SAMPLE * rate)
            add(t, "MES", _inspection(spike_line, t, bad, rng, spike=True))
            t += timedelta(minutes=30)
        labels.append(
            BusinessLabel(
                BusinessKind.PRODUCTION_DEFECTS.value,
                "QUALITY",
                spike_line.factory_id,
                spike_line.id,
                spike_line.lot_number,
                onset,
                spike_line.supplier_code,
            )
        )
    if disrupted is not None:
        drain_at = onset - timedelta(minutes=20)
        target = disrupted.daily_usage * 4.8  # under five days of cover, still covered by the open order
        qty = round(stock_at(disrupted, drain_at) - target, 3)
        if qty > 0:
            add(
                drain_at,
                "ERP",
                {
                    "type": "inventory.issued",
                    "factory_code": disrupted.factory_code,
                    "sku": disrupted.sku,
                    "quantity": qty,
                    "reason": "Demand surge: expedited customer order",
                },
            )
        add(
            onset,
            "ERP",
            {
                "type": "supplier.status_changed",
                "supplier_code": disrupted.supplier_code,
                "status": "DISRUPTED",
                "note": "Plant fire; shipments suspended until further notice",
            },
        )
        add(
            onset + timedelta(minutes=5),
            "ERP",
            {
                "type": "purchase_order.delayed",
                "po_number": disrupted.open_po,
                "expected_delivery": (onset + timedelta(days=30)).date().isoformat(),
            },
        )
        labels.append(
            BusinessLabel(
                BusinessKind.SUPPLIER_DISRUPTION.value,
                "SUPPLY",
                disrupted.factory_id,
                None,
                disrupted.sku,
                onset,
                disrupted.supplier_code,
            )
        )
    if shortage is not None:
        at = onset + timedelta(hours=1)
        qty = round(stock_at(shortage, at) - shortage.daily_usage * 1.5, 3)
        add(
            at,
            "ERP",
            {
                "type": "inventory.issued",
                "factory_code": shortage.factory_code,
                "sku": shortage.sku,
                "quantity": qty,
                "movement_type": "SCRAP",
                "reason": "Contaminated stock written off",
            },
        )
        labels.append(
            BusinessLabel(BusinessKind.MATERIAL_SHORTAGE.value, "SUPPLY", shortage.factory_id, None, shortage.sku, at)
        )
    if slow_line is not None:
        labels.append(
            BusinessLabel(
                BusinessKind.SCHEDULE_SLIP.value,
                "PRODUCTION",
                slow_line.factory_id,
                slow_line.id,
                slow_line.order_number,
                onset,
            )
        )
    events.sort(key=lambda e: (e.at, e.event_id))
    return events, labels


def _inspection(line: LineInfo, at: datetime, bad: int, rng: random.Random, *, spike: bool) -> dict[str, Any]:
    defects: list[dict[str, Any]] = []
    if bad:
        if spike:
            main = max(1, round(bad * 0.8))
            defects.append(
                {
                    "defect_code": "MAT-INCLUSION",
                    "category": "MATERIAL",
                    "severity": "MAJOR",
                    "quantity": main,
                    "asset_tag": line.asset_tags[1] if len(line.asset_tags) > 1 else None,
                    "sku": line.lot_sku,
                    "lot_number": line.lot_number,
                }
            )
            if bad > main:
                defects.append(
                    {"defect_code": "SRF-SCRATCH", "category": "SURFACE", "severity": "MINOR", "quantity": bad - main}
                )
        else:
            code, category = rng.choice([("SRF-SCRATCH", "SURFACE"), ("DIM-LEN", "DIMENSIONAL")])
            defects.append(
                {
                    "defect_code": code,
                    "category": category,
                    "severity": "MINOR",
                    "quantity": bad,
                    "asset_tag": rng.choice(line.asset_tags) if line.asset_tags else None,
                }
            )
    return {
        "type": "inspection.recorded",
        "batch_number": line.batch_number,
        "inspection_type": "FINAL",
        "sample_size": SAMPLE,
        "defective_units": bad,
        "result": "FAIL" if bad / SAMPLE >= 0.05 else "PASS",
        "inspected_at": at.isoformat(),
        "defects": [{k: v for k, v in d.items() if v is not None} for d in defects],
    }


# ------------------------------------------------------------------ scoring


@dataclass
class BusinessResult:
    labels: list[BusinessLabel]
    detected: dict[int, datetime] = field(default_factory=dict)  # label index -> first tick it was detected
    incidents: list[dict[str, Any]] = field(default_factory=list)  # business incidents the run opened
    false_positives: list[dict[str, Any]] = field(default_factory=list)
    events: int = 0
    rejected: list[str] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return len(self.detected) / len(self.labels) if self.labels else 1.0

    @property
    def precision(self) -> float:
        return 1 - len(self.false_positives) / len(self.incidents) if self.incidents else 1.0

    def summary(self) -> dict[str, Any]:
        per_kind: dict[str, dict[str, Any]] = {}
        for i, label in enumerate(self.labels):
            k = per_kind.setdefault(label.kind, {"labels": 0, "detected": 0, "delay_min": []})
            k["labels"] += 1
            if i in self.detected:
                k["detected"] += 1
                k["delay_min"].append((self.detected[i] - label.onset).total_seconds() / 60)
        for k in per_kind.values():
            d = k.pop("delay_min")
            k["recall"] = round(k["detected"] / k["labels"], 3)
            if d:
                k["delay_min"] = {"median": round(statistics.median(d), 1), "max": round(max(d), 1)}
        return {
            "labels": len(self.labels),
            "detected": len(self.detected),
            "recall": round(self.recall, 3),
            "incidents": len(self.incidents),
            "false_positives": len(self.false_positives),
            "precision": round(self.precision, 3),
            "events": self.events,
            "rejected_events": len(self.rejected),
            "per_kind": per_kind,
        }


def matches(label: BusinessLabel, incident: dict[str, Any]) -> bool:
    """Does this incident detect the label: right category and place, and does it name the right thing?"""
    if incident["category"] != label.category or incident["factory_id"] != label.factory_id:
        return False
    details = incident["details"] or {}
    if label.category == "QUALITY":
        lot = details.get("top_lot") or {}
        return incident["line_id"] == label.line_id and lot.get("lot_number") == label.entity
    if label.category == "PRODUCTION":  # entity = the order in progress; any order of the line may be the late one
        return incident["line_id"] == label.line_id and bool(details.get("orders"))
    return any(
        i.get("sku") == label.entity and i.get("severity") in ("HIGH", "CRITICAL") for i in details.get("items", [])
    )


def covers(labels: list[BusinessLabel], incident: dict[str, Any]) -> bool:
    """A true positive: the incident is about a labelled problem (category and place)."""
    return any(
        incident["category"] == lb.category
        and incident["factory_id"] == lb.factory_id
        and (lb.line_id is None or incident["line_id"] == lb.line_id)
        for lb in labels
    )


def business_incidents(conn: Connection, org_id: uuid.UUID, since: datetime) -> list[dict[str, Any]]:
    """Business incidents opened or updated (wall clock) since ``since``."""
    rows = conn.execute(
        text("""SELECT id, category, factory_id, line_id, severity, title, details, opened_at FROM incidents
                WHERE organization_id = :o AND category <> 'EQUIPMENT' AND updated_at >= :since
                ORDER BY opened_at"""),
        {"o": org_id, "since": since},
    ).mappings()
    return [dict(r) for r in rows]


def default_start(hours: int, now: datetime | None = None) -> datetime:
    now = (now or datetime.now(UTC)).replace(second=0, microsecond=0)
    return now - timedelta(hours=hours, minutes=5)


# ------------------------------------------------------------------ in-process run


async def evaluate(settings: Any, world: World, events: list[FeedEvent], labels: list[BusinessLabel]) -> BusinessResult:
    """Feed ``events`` tick by tick through the integration service, then the business rules; score the result."""
    from factorypulse.bus.postgres import PgConsumer
    from factorypulse.core.db import Database, make_sync_engine, set_tenant_context
    from factorypulse.core.errors import ProblemError
    from factorypulse.domain.context import Ctx, load_principal
    from factorypulse.domain.integrations import IntegrationEventIn, ingest
    from factorypulse.domain.production import rollup_hours, rollup_periods
    from factorypulse.incidents import business as rules
    from factorypulse.stream.runner import worker_sessionmaker

    db = Database(settings)
    worker = worker_sessionmaker(settings)
    owner = make_sync_engine(settings.database_owner_url, settings)
    result = BusinessResult(labels=labels, events=len(events))
    try:
        await PgConsumer(worker, rules.QUEUE, rules.handle_signal, base_backoff_s=0).drain()  # stale signals
        with owner.connect() as conn:
            began = conn.execute(text("SELECT now()")).scalar_one()
        pending = list(events)
        found: list[dict[str, Any]] = []
        while pending:
            tick_end = pending[0].at + TICK
            batch = [e for e in pending if e.at < tick_end]
            pending = pending[len(batch) :]
            for event in batch:
                try:
                    async with db.sessionmaker() as session, session.begin():
                        principal = await load_principal(session, world.integration_oid)
                        ctx = Ctx(db=db, session=session, principal=principal)
                        await ingest(ctx, IntegrationEventIn.model_validate(event.body()))
                except ProblemError as exc:
                    result.rejected.append(f"{event.event_id} {event.data['type']}: {exc}")
            await PgConsumer(worker, rules.QUEUE, rules.handle_signal, base_backoff_s=0).drain()
            with owner.connect() as conn:
                found = business_incidents(conn, world.org_id, began)
            for i, label in enumerate(labels):
                if i not in result.detected and any(matches(label, inc) for inc in found):
                    result.detected[i] = batch[-1].at
        result.incidents = found
        result.false_positives = [i for i in result.incidents if not covers(labels, i)]
        if events:  # the correlator's OEE rollup timer, as it would have run: agents read these metrics
            async with worker() as session, session.begin():
                await set_tenant_context(session, org_id=world.org_id, actor_type="SYSTEM")
                start = events[0].at.replace(minute=0, second=0, microsecond=0)
                end = events[-1].at + timedelta(hours=1)
                await rollup_hours(session, world.org_id, start, end)
                # Periods up to the current hour, as the live timer leaves them: a period cut at ``end`` would
                # hold only part of its hours.
                now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                await rollup_periods(session, world.org_id, start, max(end, now))
        return result
    finally:
        await db.dispose()
        await worker.kw["bind"].dispose()
        owner.dispose()
