"""Persists stream-processor outputs: machine state, anomalies and ``anomaly.detected`` events.

Per organization, one transaction writes the anomaly rows (``ON CONFLICT (organization_id, dedup_key) DO
NOTHING``) and publishes events only for rows that were actually new: the transactional outbox. A replay or
redelivery therefore produces neither duplicate anomalies nor duplicate events.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.bus.postgres import publish
from factorypulse.core import telemetry
from factorypulse.core.db import set_tenant_context
from factorypulse.events.models import AnomalyDetected, CloudEvent
from factorypulse.stream.processor import DetectedAnomaly, Envelope, MachineInfo, StateSnapshot

SOURCE = "/factorypulse/stream-processor"


async def load_registry(session: AsyncSession) -> dict[uuid.UUID, MachineInfo]:
    rows = await session.execute(text("SELECT * FROM worker_machine_registry()"))
    out = {}
    for r in rows.mappings():
        out[r["machine_id"]] = MachineInfo(
            machine_id=r["machine_id"],
            org_id=r["organization_id"],
            factory_id=r["factory_id"],
            line_id=r["line_id"],
            machine_type=r["machine_type"],
            envelopes={k: Envelope.from_profile(v) for k, v in (r["operating_profile"] or {}).items()},
            target_units_per_hour=r["target_units_per_hour"],
            scope_path=str(r["scope_path"]),
            last_seq=r["last_seq"],
        )
    return out


async def persist_outputs(
    session: AsyncSession,
    anomalies: list[DetectedAnomaly],
    states: list[StateSnapshot],
    *,
    live: bool = True,
) -> int:
    """Write outputs inside the caller's transaction. Returns the number of *new* anomalies.

    Each new anomaly gets an ``anomaly.detect`` span continuing the trace of the reading that triggered it, and
    its event is published inside that span. ``live=False`` (back-dated simulations) skips the latency metric."""
    by_org_states: dict[uuid.UUID, list[StateSnapshot]] = defaultdict(list)
    by_org_anoms: dict[uuid.UUID, list[DetectedAnomaly]] = defaultdict(list)
    for s in states:
        by_org_states[s.org_id].append(s)
    for a in anomalies:
        by_org_anoms[a.machine.org_id].append(a)
    new = 0
    for org_id in set(by_org_states) | set(by_org_anoms):
        await set_tenant_context(session, org_id=org_id, actor_type="SYSTEM")
        states_rows = [
            {
                "machine": s.machine_id,
                "org": s.org_id,
                "state": s.state,
                "readings": json.dumps(s.last_readings),
                "health": s.health_score,
                "active": s.active_anomalies,
                "hours": s.operating_hours,
                "count": s.production_count,
                "error": s.last_error_code,
                "seq": s.last_seq,
                "observed": s.observed_at,
            }
            for s in by_org_states.get(org_id, [])
        ]
        if states_rows:
            # One batched statement per org (executemany). Only move forward: a late or replayed batch must not
            # overwrite newer state.
            await session.execute(
                text("""
                    INSERT INTO machine_state (machine_id, organization_id, state, last_readings, health_score,
                        active_anomalies, operating_hours, production_count, last_error_code, last_seq, observed_at)
                    VALUES (:machine, :org, :state, CAST(:readings AS jsonb), :health, :active, :hours, :count,
                            :error, :seq, :observed)
                    ON CONFLICT (machine_id) DO UPDATE SET
                        state = EXCLUDED.state, last_readings = EXCLUDED.last_readings,
                        health_score = EXCLUDED.health_score, active_anomalies = EXCLUDED.active_anomalies,
                        operating_hours = EXCLUDED.operating_hours, production_count = EXCLUDED.production_count,
                        last_error_code = EXCLUDED.last_error_code, last_seq = EXCLUDED.last_seq,
                        observed_at = EXCLUDED.observed_at, updated_at = now()
                    WHERE machine_state.last_seq <= EXCLUDED.last_seq
                """),
                states_rows,
            )
        for a in by_org_anoms.get(org_id, []):
            info = a.machine
            inserted = (
                await session.execute(
                    text("""
                    INSERT INTO machine_anomalies (id, organization_id, machine_id, line_id, factory_id, detector,
                        anomaly_type, severity, sensor_type, window_start, window_end, evidence, dedup_key,
                        source_enqueued_at, scope_path)
                    VALUES (:id, :org, :machine, :line, :factory, :detector, :type, :severity, :sensor, :ws, :we,
                            CAST(:evidence AS jsonb), :dedup, :enq, CAST(:path AS ltree))
                    ON CONFLICT (organization_id, dedup_key) DO NOTHING
                    RETURNING id
                """),
                    {
                        "id": a.anomaly_id,
                        "org": info.org_id,
                        "machine": info.machine_id,
                        "line": info.line_id,
                        "factory": info.factory_id,
                        "detector": a.detector,
                        "type": a.anomaly_type.value,
                        "severity": a.severity.value,
                        "sensor": a.sensor_type,
                        "ws": a.window_start,
                        "we": a.window_end,
                        "evidence": json.dumps(a.evidence),
                        "dedup": a.dedup_key,
                        "enq": a.source_enqueued_at,
                        "path": info.scope_path,
                    },
                )
            ).first()
            if inserted is None:
                continue
            new += 1
            await _publish_anomaly(session, a, live=live)
    return new


async def _publish_anomaly(session: AsyncSession, a: DetectedAnomaly, *, live: bool) -> None:
    info = a.machine
    attrs = {"anomaly.type": a.anomaly_type.value, "anomaly.severity": a.severity.value, "anomaly.detector": a.detector}
    with telemetry.span(
        "anomaly.detect",
        parent=a.traceparent or False,
        attributes={
            **attrs,
            "factorypulse.org_id": str(info.org_id),
            "factorypulse.machine_id": str(info.machine_id),
            "factorypulse.line_id": str(info.line_id),
            "factorypulse.anomaly_id": str(a.anomaly_id),
            "anomaly.sensor": a.sensor_type,
        },
    ):
        telemetry.anomalies_detected.add(1, attrs)
        if live and a.source_enqueued_at is not None:
            latency = (datetime.now(UTC) - a.source_enqueued_at).total_seconds() * 1000
            if 0 <= latency < 3_600_000:  # a replay of old events is not a latency measurement
                telemetry.detection_latency_ms.record(latency, {"anomaly.type": a.anomaly_type.value})
        payload = AnomalyDetected(
            anomaly_id=a.anomaly_id,
            machine_id=info.machine_id,
            line_id=info.line_id,
            factory_id=info.factory_id,
            detector=a.detector,
            anomaly_type=a.anomaly_type,
            severity=a.severity,
            sensor_type=a.sensor_type,
            window_start=a.window_start,
            window_end=a.window_end,
            evidence=a.evidence,
            dedup_key=a.dedup_key,
            source_enqueued_at=a.source_enqueued_at,
        )
        event = CloudEvent.wrap(
            payload,
            type="com.factorypulse.anomaly.detected.v1",
            source=SOURCE,
            orgid=info.org_id,
            factoryid=info.factory_id,
            subject=f"machines/{info.machine_id}",
            id=a.anomaly_id,
            idempotencykey=a.dedup_key,
        )
        # Ordering key = production line: the correlator sees one line's anomalies in order.
        await publish(session, "anomalies", event, key=f"line:{info.line_id}")
