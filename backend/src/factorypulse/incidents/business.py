"""Business rules: incidents from business facts rather than telemetry (doc 01 §4, M5).

Consumes ``com.factorypulse.business.signal.v1`` from the ``business-rules`` subscription of ``business-events``.

* **Defect spike** (``QUALITY_INSPECTION``): over the trailing ``DEFECT_WINDOW`` of inspections on the line, the
  defect rate reaches ``DEFECT_RATE_MEDIUM`` with at least ``MIN_SAMPLE`` units sampled. One QUALITY incident per
  line; its details name the dominant defect code, machine, material lot and that lot's supplier, which is
  where an investigation starts.
* **Stock-out risk** (``SUPPLIER_STATUS``, ``INVENTORY``, ``PURCHASE_ORDER``): ``supply.items_at_risk`` finds a
  HIGH or CRITICAL item in the factory (every factory, for a supplier change). One SUPPLY incident per factory.
* **Schedule adherence** (``PRODUCTION_ORDER``, M9: a batch completed or an order changed): the line's open orders,
  run in sequence at the line's recent good-unit rate, finish more than ``SLIP_TOLERANCE`` after their due time.
  One PRODUCTION incident per line, naming the orders at risk and the rate behind the projection.

Rules are evaluated as of the signal's ``occurred_at``, so replays reproduce the same result. Re-evaluation
updates an open incident (severity only rises, details are replaced) instead of opening another, and only when
something material changed (its ``fingerprint``: severity, dominant defect code and lot, or the set of at-risk
items and their risk). Routine signals just keep the incident alive, without events or audit noise.

A HIGH or CRITICAL incident (opened, or materially changed) requests an orchestrator investigation, as the anomaly
correlator does for equipment incidents (M6): at most one task per incident per ``AGENT_COOLDOWN`` of signal time.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.bus.postgres import PoisonMessageError, publish
from factorypulse.core.ids import uuid7
from factorypulse.db.models import Factory, ProductionLine
from factorypulse.domain.supply import items_at_risk
from factorypulse.events.models import AgentTaskRequested, BusinessSignal, CloudEvent, IncidentChanged, Severity
from factorypulse.incidents.correlator import AGENT_COOLDOWN

SOURCE = "/factorypulse/business-rules"
QUEUE = "business-rules"
EVENT_TYPE = "com.factorypulse.business.signal.v1"

DEFECT_WINDOW = timedelta(hours=6)
MIN_SAMPLE = 150
DEFECT_RATE_MEDIUM = 0.08
DEFECT_RATE_HIGH = 0.15
DEFECT_RATE_CRITICAL = 0.25
REOPEN_WINDOW = timedelta(hours=24)  # an open incident older than this is not extended; a new one opens
SUPPLY_SEVERITIES = {"HIGH": Severity.HIGH, "CRITICAL": Severity.CRITICAL}
RATE_WINDOW = timedelta(
    hours=3
)  # batches that ended this recently set the line's current rate (one slow hour is noise)
SLIP_TOLERANCE = timedelta(hours=1)
SLIP_HIGH = timedelta(hours=4)
SLIP_CRITICAL = timedelta(hours=12)
SCHEDULE_HORIZON = timedelta(hours=72)  # orders due further out are not judged on today's rate


@dataclass(frozen=True)
class Finding:
    key: str
    category: str
    kind: str  # recorded in anomaly_types, e.g. DEFECT_SPIKE
    title: str
    severity: Severity
    factory_id: uuid.UUID
    line_id: uuid.UUID | None
    scope_path: str
    machine_ids: list[uuid.UUID]
    details: dict[str, Any]
    fingerprint: str


async def handle_signal(session: AsyncSession, event: CloudEvent) -> None:
    if event.type != EVENT_TYPE:
        raise PoisonMessageError(f"unexpected event type {event.type}")
    sig = BusinessSignal.model_validate(event.data)
    findings: list[Finding] = []
    if sig.kind == "QUALITY_INSPECTION":
        if sig.line_id is None:
            raise PoisonMessageError("QUALITY_INSPECTION signal without line_id")
        finding = await defect_spike(session, sig.line_id, sig.occurred_at)
        findings = [finding] if finding else []
    elif sig.kind == "PRODUCTION_ORDER":
        if sig.line_id is None:
            raise PoisonMessageError("PRODUCTION_ORDER signal without line_id")
        finding = await schedule_risk(session, sig.line_id, sig.occurred_at)
        findings = [finding] if finding else []
    else:
        findings = await stockout_risk(session, sig.factory_id, sig.occurred_at)
    for finding in findings:
        await upsert_incident(session, event.orgid, finding, sig.occurred_at, cause=f"{sig.kind}:{sig.entity_id}")


# ------------------------------------------------------------------ rules


def _defect_severity(rate: float) -> Severity | None:
    if rate >= DEFECT_RATE_CRITICAL:
        return Severity.CRITICAL
    if rate >= DEFECT_RATE_HIGH:
        return Severity.HIGH
    if rate >= DEFECT_RATE_MEDIUM:
        return Severity.MEDIUM
    return None


async def defect_spike(session: AsyncSession, line_id: uuid.UUID, at: datetime) -> Finding | None:
    since = at - DEFECT_WINDOW
    totals = (
        await session.execute(
            text("""SELECT coalesce(sum(sample_size), 0) AS sampled, coalesce(sum(defective_units), 0) AS bad,
                           count(*) AS inspections
                    FROM quality_inspections WHERE line_id = :l AND inspected_at > :since AND inspected_at <= :at"""),
            {"l": line_id, "since": since, "at": at},
        )
    ).one()
    if totals.sampled < MIN_SAMPLE:
        return None
    rate = totals.bad / totals.sampled
    severity = _defect_severity(rate)
    if severity is None:
        return None

    async def top(group_sql: str, join_sql: str = "") -> list[Any]:
        rows = await session.execute(
            text(f"""SELECT {group_sql} AS k, sum(d.quantity) AS units
                     FROM defects d JOIN quality_inspections q ON q.id = d.inspection_id {join_sql}
                     WHERE d.line_id = :l AND q.inspected_at > :since AND q.inspected_at <= :at
                       AND {group_sql} IS NOT NULL
                     GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 3"""),  # noqa: S608 - fixed column expressions only
            {"l": line_id, "since": since, "at": at},
        )
        return list(rows.all())

    codes = await top("d.defect_code")
    machines = await top("d.machine_id")
    lots = await top("d.lot_id")
    total_units = sum(r.units for r in codes) or 1
    lot_info: dict[str, Any] | None = None
    if lots:
        row = (
            await session.execute(
                text("""SELECT l.id, l.lot_number, i.id AS item_id, i.sku, s.id AS supplier_id, s.code AS supplier_code,
                               s.name AS supplier_name
                        FROM material_lots l JOIN inventory_items i ON i.id = l.inventory_item_id
                        LEFT JOIN suppliers s ON s.id = l.supplier_id WHERE l.id = :id"""),
                {"id": lots[0].k},
            )
        ).one()
        lot_info = {
            "lot_id": str(row.id),
            "lot_number": row.lot_number,
            "inventory_item_id": str(row.item_id),
            "sku": row.sku,
            "supplier_id": str(row.supplier_id) if row.supplier_id else None,
            "supplier_code": row.supplier_code,
            "supplier_name": row.supplier_name,
            "share": round(lots[0].units / total_units, 3),
        }
    line = (await session.execute(select(ProductionLine).where(ProductionLine.id == line_id))).scalar_one()
    factory_id = (
        await session.execute(text("SELECT d.factory_id FROM departments d WHERE d.id = :d"), {"d": line.department_id})
    ).scalar_one()
    top_code = codes[0].k if codes else None
    return Finding(
        key=f"quality:line:{line_id}",
        category="QUALITY",
        kind="DEFECT_SPIKE",
        title=f"Defect rate {rate:.0%} on {line.name}" + (f" ({top_code})" if top_code else ""),
        severity=severity,
        factory_id=factory_id,
        line_id=line_id,
        scope_path=str(line.scope_path),
        machine_ids=[r.k for r in machines],
        fingerprint=f"{severity.value}|{top_code}|{lot_info['lot_id'] if lot_info else ''}",
        details={
            "rule": "defect_spike",
            "window_hours": DEFECT_WINDOW.total_seconds() / 3600,
            "inspections": totals.inspections,
            "sampled_units": totals.sampled,
            "defective_units": totals.bad,
            "defect_rate": round(rate, 4),
            "top_defect_codes": [
                {"defect_code": r.k, "units": r.units, "share": round(r.units / total_units, 3)} for r in codes
            ],
            "top_machines": [{"machine_id": str(r.k), "units": r.units} for r in machines],
            "top_lot": lot_info,
        },
    )


async def stockout_risk(session: AsyncSession, factory_id: uuid.UUID | None, at: datetime) -> list[Finding]:
    factories = (
        await session.execute(
            select(Factory).where(Factory.id == factory_id) if factory_id else select(Factory).order_by(Factory.code)
        )
    ).scalars()
    findings = []
    for factory in factories:
        risks = await items_at_risk(session, factory_ids=[factory.id], today=at.date())
        serious = [r for r in risks if r.severity in SUPPLY_SEVERITIES]
        if not serious:
            continue
        severity = max((SUPPLY_SEVERITIES[r.severity] for r in serious), key=lambda s: s.rank)
        worst = min(serious, key=lambda r: r.days_of_cover if r.days_of_cover is not None else 0.0)
        more = f" and {len(serious) - 1} more" if len(serious) > 1 else ""
        findings.append(
            Finding(
                key=f"supply:factory:{factory.id}",
                category="SUPPLY",
                kind="STOCKOUT_RISK",
                title=f"Stock-out risk at {factory.name}: {worst.sku}{more}",
                severity=severity,
                factory_id=factory.id,
                line_id=None,
                scope_path=str(factory.scope_path),
                machine_ids=[],
                fingerprint="|".join([severity.value, *sorted(f"{r.sku}:{r.severity}" for r in risks)]),
                details={
                    "rule": "stockout_risk",
                    "as_of": at.date().isoformat(),
                    "items": [r.model_dump(mode="json") for r in risks[:20]],
                },
            )
        )
    return findings


def _slip_severity(slip: timedelta, priority: int) -> Severity | None:
    if slip <= SLIP_TOLERANCE:
        return None
    level = 2 if slip > SLIP_CRITICAL else 1 if slip > SLIP_HIGH else 0
    if priority <= 1:  # a top-priority order is one level more urgent
        level += 1
    return [Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL][min(level, 2)]


async def schedule_risk(session: AsyncSession, line_id: uuid.UUID, at: datetime) -> Finding | None:
    """Project the line's open orders at its recent rate and flag those finishing after their due time.

    Rate = good units of the batches run entirely within the last ``RATE_WINDOW`` / the time since the earliest
    of them started (at least an hour), so a line that just started is not judged on an empty window. Orders run
    one after another: IN_PROGRESS first, then by priority and planned start. Without recent batches there is no
    evidence and no finding (a stopped line is an EQUIPMENT matter, raised from telemetry)."""
    line = await session.get(ProductionLine, line_id)
    if line is None:
        return None
    factory_id = await session.scalar(
        text("SELECT factory_id FROM departments WHERE id = :d"), {"d": line.department_id}
    )
    rate_row = (
        await session.execute(
            text("""SELECT coalesce(sum(units_produced - units_scrapped), 0) AS good, min(started_at) AS first,
                           count(*) AS batches
                    FROM production_batches
                    WHERE line_id = :line AND started_at >= :since AND ended_at <= :at"""),
            {"line": line_id, "since": at - RATE_WINDOW, "at": at},
        )
    ).one()
    if not rate_row.batches:
        return None
    span_h = max((at - rate_row.first).total_seconds() / 3600, 1.0)
    rate = float(rate_row.good) / span_h
    orders = (
        await session.execute(
            text("""SELECT id, order_number, sku, status, priority, quantity_planned, quantity_completed, due_at,
                           planned_start
                    FROM production_orders
                    WHERE line_id = :line AND status IN ('RELEASED', 'IN_PROGRESS') AND due_at <= :horizon
                    ORDER BY (status = 'IN_PROGRESS') DESC, priority, planned_start"""),
            {"line": line_id, "horizon": at + SCHEDULE_HORIZON},
        )
    ).all()
    target = float(line.target_units_per_hour or 0)
    at_risk: list[dict[str, Any]] = []
    severity: Severity | None = None
    finish = at
    for o in orders:
        remaining = max(o.quantity_planned - o.quantity_completed, 0)
        if rate <= 0:
            slip = timedelta(days=365)
            projected = None
        else:
            finish = finish + timedelta(hours=remaining / rate)
            slip, projected = finish - o.due_at, finish
        s = _slip_severity(slip, o.priority)
        if s is None:
            continue
        severity = s if severity is None or s.rank > severity.rank else severity
        at_risk.append(
            {
                "production_order_id": str(o.id),
                "order_number": o.order_number,
                "sku": o.sku,
                "status": o.status,
                "priority": o.priority,
                "remaining_units": remaining,
                "due_at": o.due_at.isoformat(),
                "projected_finish": projected.isoformat() if projected else None,
                "slip_hours": round(slip.total_seconds() / 3600, 1) if projected else None,
                "severity": s.value,
            }
        )
    if severity is None:
        return None
    worst = at_risk[0]
    more = f" and {len(at_risk) - 1} more" if len(at_risk) > 1 else ""
    slip_text = f"{worst['slip_hours']} h late" if worst["slip_hours"] is not None else "no output"
    return Finding(
        key=f"production:line:{line_id}",
        category="PRODUCTION",
        kind="SCHEDULE_SLIP",
        title=f"Schedule at risk on {line.name}: {worst['order_number']} {slip_text}{more}",
        severity=severity,
        factory_id=factory_id,
        line_id=line_id,
        scope_path=str(line.scope_path),
        machine_ids=[],
        # Orders and their severities only: routine batches at the same pace are not a material change.
        fingerprint="|".join([severity.value, *(f"{o['order_number']}:{o['severity']}" for o in at_risk)]),
        details={
            "rule": "schedule_adherence",
            "as_of": at.isoformat(),
            "rate_per_hour": round(rate, 1),
            "target_per_hour": target or None,
            "rate_vs_target": round(rate / target, 3) if target else None,
            "rate_window_hours": round(span_h, 1),
            "batches_in_window": rate_row.batches,
            "orders": at_risk[:20],
        },
    )


# ------------------------------------------------------------------ incidents


async def upsert_incident(session: AsyncSession, org: uuid.UUID, f: Finding, at: datetime, *, cause: str) -> None:
    # Serialize per key, as the anomaly correlator does, so two signals cannot open two incidents.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"{org}:{f.key}"})
    current = (
        await session.execute(
            text("""SELECT id, severity, status, details->>'fingerprint' AS fingerprint, last_agent_task_at
                    FROM incidents
                    WHERE correlation_key = :key AND status <> 'RESOLVED' AND last_anomaly_at >= :since
                    ORDER BY last_anomaly_at DESC LIMIT 1 FOR UPDATE"""),
            {"key": f.key, "since": at - REOPEN_WINDOW},
        )
    ).first()
    details = json.dumps({**f.details, "fingerprint": f.fingerprint}, default=str)
    if current is not None and current.fingerprint == f.fingerprint:
        await session.execute(
            text("UPDATE incidents SET last_anomaly_at = greatest(last_anomaly_at, :at) WHERE id = :id"),
            {"at": at, "id": current.id},
        )
        return
    last_task = None if current is None else current.last_agent_task_at
    if current is None:
        incident_id = uuid7()
        severity, status, change = f.severity, "OPEN", "opened"
        await session.execute(
            text("""
                INSERT INTO incidents (id, organization_id, factory_id, line_id, correlation_key, title, severity,
                    category, details, anomaly_types, machine_ids, anomaly_count, opened_at, last_anomaly_at,
                    scope_path)
                VALUES (:id, :org, :factory, :line, :key, :title, :severity, :category, CAST(:details AS jsonb),
                        ARRAY[:kind], CAST(:machines AS uuid[]), 1, :at, :at, CAST(:path AS ltree))
            """),
            {
                "id": incident_id,
                "org": org,
                "factory": f.factory_id,
                "line": f.line_id,
                "key": f.key,
                "title": f.title,
                "severity": severity.value,
                "category": f.category,
                "details": details,
                "kind": f.kind,
                "machines": [str(m) for m in f.machine_ids],
                "at": at,
                "path": f.scope_path,
            },
        )
    else:
        incident_id, status, change = current.id, current.status, "updated"
        severity = max(Severity(current.severity), f.severity, key=lambda s: s.rank)
        await session.execute(
            text("""
                UPDATE incidents SET severity = :severity, title = :title, details = CAST(:details AS jsonb),
                    machine_ids = (SELECT coalesce(array_agg(DISTINCT x), '{}')
                                   FROM unnest(machine_ids || CAST(:machines AS uuid[])) x),
                    anomaly_count = anomaly_count + 1, last_anomaly_at = greatest(last_anomaly_at, :at),
                    updated_at = now(), version = version + 1
                WHERE id = :id
            """),
            {
                "severity": severity.value,
                "title": f.title,
                "details": details,
                "machines": [str(m) for m in f.machine_ids],
                "at": at,
                "id": incident_id,
            },
        )
    await session.execute(
        text("""INSERT INTO audit_events (organization_id, actor_type, action, resource_type, resource_id, outcome,
                    details) VALUES (:org, 'SYSTEM', :action, 'incident', :id, 'SUCCESS', CAST(:details AS jsonb))"""),
        {
            "org": org,
            "action": f"incident.{'open' if change == 'opened' else 'correlate'}",
            "id": incident_id,
            "details": json.dumps({"rule": f.details.get("rule"), "cause": cause, "severity": severity.value}),
        },
    )
    await publish(
        session,
        "incidents",
        CloudEvent.wrap(
            IncidentChanged(
                incident_id=incident_id,
                factory_id=f.factory_id,
                line_id=f.line_id,
                severity=severity,
                status=status,
                title=f.title,
                anomaly_ids=[],
                machine_ids=f.machine_ids,
            ),
            type=f"com.factorypulse.incident.{change}.v1",
            source=SOURCE,
            orgid=org,
            factoryid=f.factory_id,
            subject=f"incidents/{incident_id}",
        ),
        key=f"incident:{incident_id}",
    )
    if severity.rank >= Severity.HIGH.rank and (last_task is None or at - last_task >= AGENT_COOLDOWN):
        await _request_investigation(session, org, incident_id, f.factory_id, at)


async def _request_investigation(
    session: AsyncSession, org: uuid.UUID, incident_id: uuid.UUID, factory_id: uuid.UUID, at: datetime
) -> None:
    bucket = int(at.timestamp() // AGENT_COOLDOWN.total_seconds())
    task = AgentTaskRequested(
        task_id=uuid.uuid5(uuid.NAMESPACE_URL, f"{incident_id}:{bucket}"),
        incident_id=incident_id,
        agent_key="orchestrator",
        trigger="INCIDENT",
        idempotency_key=f"incident:{incident_id}:{bucket}",
    )
    await publish(
        session,
        "agent-tasks",
        CloudEvent.wrap(
            task,
            type="com.factorypulse.agent.task.requested.v1",
            source=SOURCE,
            orgid=org,
            factoryid=factory_id,
            subject=f"incidents/{incident_id}",
            id=task.task_id,
            idempotencykey=task.idempotency_key,
        ),
        key=f"incident:{incident_id}",
    )
    await session.execute(
        text("UPDATE incidents SET last_agent_task_at = :t WHERE id = :i"), {"t": at, "i": incident_id}
    )
