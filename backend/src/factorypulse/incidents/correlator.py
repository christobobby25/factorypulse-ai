"""Incident correlation: the second stage of the escalation funnel (doc 01 §4).

Anomalies on the same production line within ``WINDOW`` merge into one incident. OFFLINE anomalies merge per
*factory*, because a utility failure takes down many lines at once and should surface as one incident, not
twenty. HIGH/CRITICAL incidents request an agent investigation, at most once per ``AGENT_COOLDOWN``.

Correlation uses event time throughout, so replays reproduce the same incidents.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.bus.postgres import PoisonMessageError, publish
from factorypulse.core.ids import uuid7
from factorypulse.events.models import (
    AgentTaskRequested,
    AnomalyDetected,
    AnomalyType,
    CloudEvent,
    IncidentChanged,
    Severity,
)

WINDOW = timedelta(minutes=15)
AGENT_COOLDOWN = timedelta(minutes=15)
SOURCE = "/factorypulse/incident-correlator"
QUEUE = "correlator"

TITLES = {
    AnomalyType.OVERHEATING: "Overheating",
    AnomalyType.ABNORMAL_VIBRATION: "Abnormal vibration",
    AnomalyType.DEGRADATION: "Equipment degradation",
    AnomalyType.OUT_OF_RANGE: "Out-of-range readings",
    AnomalyType.FAULT: "Machine fault",
    AnomalyType.OFFLINE: "Machines offline",
    AnomalyType.THROUGHPUT_DROP: "Throughput drop",
}


async def handle_anomaly(session: AsyncSession, event: CloudEvent) -> None:
    if event.type != "com.factorypulse.anomaly.detected.v1":
        raise PoisonMessageError(f"unexpected event type {event.type}")
    a = AnomalyDetected.model_validate(event.data)
    org = event.orgid

    row = (
        await session.execute(
            text("""
            SELECT a.incident_id, a.scope_path::text, m.name, m.asset_tag, f.name AS factory_name
            FROM machine_anomalies a
            JOIN machines m ON m.id = a.machine_id
            JOIN factories f ON f.id = a.factory_id
            WHERE a.id = :id
        """),
            {"id": a.anomaly_id},
        )
    ).first()
    if row is None:
        raise PoisonMessageError(f"anomaly {a.anomaly_id} not found for org {org}")
    if row.incident_id is not None:
        return  # already correlated: redelivery is a no-op

    offline = a.anomaly_type is AnomalyType.OFFLINE
    key = f"factory:{a.factory_id}:offline" if offline else f"line:{a.line_id}"
    machine_path: str = row.scope_path
    labels = machine_path.split(".")
    # o.f.d.l.m → factory scope = first two labels; line scope = all but the machine label
    scope_path = ".".join(labels[:2]) if offline else ".".join(labels[:-1])
    # Serialize correlation per key, so concurrent consumers cannot open two incidents for one line.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"{org}:{key}"})

    incident = (
        await session.execute(
            text("""
            SELECT id, severity, status, last_agent_task_at FROM incidents
            WHERE correlation_key = :key AND status <> 'RESOLVED' AND last_anomaly_at >= :since
            ORDER BY last_anomaly_at DESC LIMIT 1
            FOR UPDATE
        """),
            {"key": key, "since": a.window_start - WINDOW},
        )
    ).first()

    if incident is None:
        incident_id = uuid7()
        title = (
            f"{TITLES[a.anomaly_type]} at {row.factory_name}"
            if offline
            else f"{TITLES[a.anomaly_type]} on {row.name} ({row.asset_tag})"
        )
        await session.execute(
            text("""
                INSERT INTO incidents (id, organization_id, factory_id, line_id, correlation_key, title, severity,
                    anomaly_types, machine_ids, anomaly_count, opened_at, last_anomaly_at, scope_path)
                VALUES (:id, :org, :factory, :line, :key, :title, :severity, ARRAY[:type],
                        ARRAY[CAST(:machine AS uuid)],
                        1, :at, :at, CAST(:path AS ltree))
            """),
            {
                "id": incident_id,
                "org": org,
                "factory": a.factory_id,
                "line": None if offline else a.line_id,
                "key": key,
                "title": title,
                "severity": a.severity.value,
                "type": a.anomaly_type.value,
                "machine": a.machine_id,
                "at": a.window_start,
                "path": scope_path,
            },
        )
        severity, status, last_task, change = a.severity, "OPEN", None, "opened"
    else:
        incident_id = incident.id
        severity = max(Severity(incident.severity), a.severity, key=lambda s: s.rank)
        await session.execute(
            text("""
                UPDATE incidents SET
                    severity = :severity,
                    anomaly_types = (SELECT array_agg(DISTINCT t) FROM unnest(anomaly_types || ARRAY[:type]) t),
                    machine_ids = (SELECT array_agg(DISTINCT x)
                                   FROM unnest(machine_ids || ARRAY[CAST(:machine AS uuid)]) x),
                    anomaly_count = anomaly_count + 1,
                    last_anomaly_at = greatest(last_anomaly_at, :at),
                    updated_at = now(), version = version + 1
                WHERE id = :id
            """),
            {
                "severity": severity.value,
                "type": a.anomaly_type.value,
                "machine": a.machine_id,
                "at": a.window_start,
                "id": incident_id,
            },
        )
        status, last_task, change = incident.status, incident.last_agent_task_at, "updated"

    await session.execute(
        text("UPDATE machine_anomalies SET incident_id = :i WHERE id = :a"), {"i": incident_id, "a": a.anomaly_id}
    )
    await session.execute(
        text("""INSERT INTO audit_events (organization_id, actor_type, action, resource_type, resource_id, outcome,
                    details) VALUES (:org, 'SYSTEM', :action, 'incident', :id, 'SUCCESS', CAST(:details AS jsonb))"""),
        {
            "org": org,
            "action": f"incident.{'open' if change == 'opened' else 'correlate'}",
            "id": incident_id,
            "details": json.dumps({"anomaly_id": str(a.anomaly_id), "anomaly_type": a.anomaly_type.value}),
        },
    )

    ids = (
        await session.execute(
            text(
                "SELECT array_agg(a.id), i.machine_ids, i.title FROM incidents i "
                "LEFT JOIN machine_anomalies a ON a.incident_id = i.id WHERE i.id = :i "
                "GROUP BY i.machine_ids, i.title"
            ),
            {"i": incident_id},
        )
    ).one()
    await publish(
        session,
        "incidents",
        CloudEvent.wrap(
            IncidentChanged(
                incident_id=incident_id,
                factory_id=a.factory_id,
                line_id=None if offline else a.line_id,
                severity=severity,
                status=status,
                title=ids[2],
                anomaly_ids=ids[0] or [],
                machine_ids=ids[1] or [],
            ),
            type=f"com.factorypulse.incident.{change}.v1",
            source=SOURCE,
            orgid=org,
            factoryid=a.factory_id,
            subject=f"incidents/{incident_id}",
        ),
        key=f"incident:{incident_id}",
    )

    if severity.rank >= Severity.HIGH.rank and _cooldown_elapsed(last_task, a.window_start):
        bucket = int(a.window_start.timestamp() // AGENT_COOLDOWN.total_seconds())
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
                factoryid=a.factory_id,
                subject=f"incidents/{incident_id}",
                id=task.task_id,
                idempotencykey=task.idempotency_key,
            ),
            key=f"incident:{incident_id}",
        )
        await session.execute(
            text("UPDATE incidents SET last_agent_task_at = :t WHERE id = :i"), {"t": a.window_start, "i": incident_id}
        )


def _cooldown_elapsed(last: datetime | None, now: datetime) -> bool:
    return last is None or now - last >= AGENT_COOLDOWN
