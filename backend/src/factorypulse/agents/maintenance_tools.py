"""Predictive Maintenance tools (doc 06 §2). Read tools summarize; the two ✎ tools only create *pending*
approval requests, after the deterministic action validators in ``domain.approvals``.

Time windows are anchored at the machine's last observation, not the wall clock, so investigations of replayed
or delayed data look at the right period.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from factorypulse.agents.gateway import RunContext, ToolSpec, untrusted
from factorypulse.core.errors import NotFoundError
from factorypulse.db.models import Machine, MachineModel, MachineState
from factorypulse.domain import approvals, maintenance, operations
from factorypulse.domain.approvals import AgentOrigin
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.context import Ctx

SensorType = Literal["TEMPERATURE", "VIBRATION", "PRESSURE", "RPM", "POWER"]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IncidentArgs(_Args):
    incident_id: uuid.UUID


class MachineArgs(_Args):
    machine_id: uuid.UUID


class AnomalyArgs(_Args):
    machine_id: uuid.UUID
    hours: int = Field(default=72, ge=1, le=720, description="Look-back window before the last observation")
    limit: int = Field(default=20, ge=1, le=50)


class HistoryArgs(_Args):
    machine_id: uuid.UUID
    sensor_type: SensorType
    hours: int = Field(default=6, ge=1, le=720, description="Look-back window (max 30 days)")


class MaintenanceHistoryArgs(_Args):
    machine_id: uuid.UUID
    limit: int = Field(default=10, ge=1, le=50)


class WorkOrderProposalArgs(_Args):
    machine_id: uuid.UUID
    incident_id: uuid.UUID | None = None
    type: Literal["PREVENTIVE", "CORRECTIVE", "PREDICTIVE", "INSPECTION"]
    priority: Literal["P1", "P2", "P3", "P4"]
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    justification: str = Field(min_length=3, max_length=2000)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)


class ShutdownProposalArgs(_Args):
    machine_id: uuid.UUID
    incident_id: uuid.UUID | None = None
    reason: str = Field(min_length=3, max_length=2000)
    justification: str = Field(min_length=3, max_length=2000)
    evidence_refs: list[str] = Field(min_length=1, max_length=20)


def _iso(ts: datetime | date | None) -> str | None:
    return ts.isoformat() if ts else None


def _anomaly(a: Any) -> dict[str, Any]:
    return {
        "anomaly_id": str(a.id),
        "machine_id": str(a.machine_id),
        "type": a.anomaly_type,
        "severity": a.severity,
        "sensor_type": a.sensor_type,
        "window_start": _iso(a.window_start),
        "status": a.status,
        "evidence": a.evidence,
    }


async def _last_observed(ctx: Ctx, machine_id: uuid.UUID) -> datetime | None:
    return (
        await ctx.session.execute(select(MachineState.observed_at).where(MachineState.machine_id == machine_id))
    ).scalar()


# ------------------------------------------------------------------ read tools


async def get_incident(ctx: Ctx, args: IncidentArgs, run: RunContext) -> dict[str, Any]:
    inc = await operations.get_incident(ctx, args.incident_id)
    machines = (await ctx.session.execute(select(Machine).where(Machine.id.in_(inc.machine_ids[:50])))).scalars()
    visible = {m.id: m for m in machines if ctx.principal.can_see("asset:read", m.scope_path)}
    counts: dict[uuid.UUID, int] = {}
    for a in inc.anomalies:
        counts[a.machine_id] = counts.get(a.machine_id, 0) + 1
    return {
        "incident_id": str(inc.id),
        "title": inc.title,
        "status": inc.status,
        "severity": inc.severity,
        "category": inc.category,
        "factory_id": str(inc.factory_id),
        "line_id": str(inc.line_id) if inc.line_id else None,
        "anomaly_types": inc.anomaly_types,
        "opened_at": _iso(inc.opened_at),
        "last_anomaly_at": _iso(inc.last_anomaly_at),
        "anomaly_count": inc.anomaly_count,
        "machines": [
            {
                "machine_id": str(m.id),
                "asset_tag": m.asset_tag,
                "name": m.name,
                "criticality": m.criticality,
                "anomalies": counts.get(m.id, 0),
            }
            for m in sorted(visible.values(), key=lambda m: -counts.get(m.id, 0))
        ],
        "anomalies": [_anomaly(a) for a in inc.anomalies[-20:]],
        "resolution_note": untrusted(inc.resolution_note),
        # Business-rule evidence (QUALITY / SUPPLY incidents): computed by the rules, not free text.
        "details": {k: v for k, v in inc.details.items() if k != "fingerprint"},
    }


async def get_machine_status(ctx: Ctx, args: MachineArgs, run: RunContext) -> dict[str, Any]:
    machine: Machine = await load_asset(ctx, KINDS["machine"], args.machine_id)
    model = await ctx.session.get(MachineModel, machine.machine_model_id)
    try:
        state: dict[str, Any] | None = (await operations.get_machine_state(ctx, args.machine_id)).model_dump(
            mode="json"
        )
    except NotFoundError:
        state = None
    return {
        "machine_id": str(machine.id),
        "asset_tag": machine.asset_tag,
        "name": machine.name,
        "criticality": machine.criticality,
        "installed_on": str(machine.installed_on) if machine.installed_on else None,
        "model": {
            "manufacturer": model.manufacturer,
            "model": model.model,
            "machine_type": model.machine_type,
            "operating_envelope": model.operating_profile,
        }
        if model
        else None,
        "state": state,
        "notes": untrusted(machine.notes),
    }


async def get_machine_anomalies(ctx: Ctx, args: AnomalyArgs, run: RunContext) -> dict[str, Any]:
    anchor = await _last_observed(ctx, args.machine_id)
    since = anchor - timedelta(hours=args.hours) if anchor else None
    page = await operations.list_anomalies(
        ctx,
        factory_id=None,
        line_id=None,
        machine_id=args.machine_id,
        incident_id=None,
        status=None,
        min_severity=None,
        anomaly_type=None,
        since=since,
        cursor=None,
        limit=args.limit,
    )
    return {"machine_id": str(args.machine_id), "since": _iso(since), "anomalies": [_anomaly(a) for a in page.items]}


async def get_machine_history(ctx: Ctx, args: HistoryArgs, run: RunContext) -> dict[str, Any]:
    end = await _last_observed(ctx, args.machine_id)
    if end is None:
        await operations.get_machine_state(ctx, args.machine_id)  # 404/403 as appropriate
        raise NotFoundError("No telemetry for this machine")
    end = end + timedelta(seconds=1)
    series = await operations.telemetry_series(
        ctx,
        args.machine_id,
        sensor_type=args.sensor_type,
        start=end - timedelta(hours=args.hours),
        end=end,
        bin_seconds=None,
    )
    pts = series.points
    if not pts:
        return {"machine_id": str(args.machine_id), "sensor_type": args.sensor_type, "points": 0}
    span_h = max((pts[-1].ts - pts[0].ts).total_seconds() / 3600, 1e-9)
    return {
        "machine_id": str(args.machine_id),
        "sensor_type": args.sensor_type,
        "from": _iso(series.start),
        "to": _iso(series.end),
        "bin_seconds": series.bin_seconds,
        "points": len(pts),
        "first_avg": round(pts[0].avg, 3),
        "last_avg": round(pts[-1].avg, 3),
        "min": round(min(p.min for p in pts), 3),
        "max": round(max(p.max for p in pts), 3),
        "mean": round(sum(p.avg * p.n for p in pts) / max(1, sum(p.n for p in pts)), 3),
        "trend_per_hour": round((pts[-1].avg - pts[0].avg) / span_h, 3) if len(pts) > 1 else 0.0,
        "recent": [{"ts": _iso(p.ts), "avg": round(p.avg, 3), "max": round(p.max, 3)} for p in pts[-12:]],
    }


async def get_maintenance_history(ctx: Ctx, args: MaintenanceHistoryArgs, run: RunContext) -> dict[str, Any]:
    rows = await maintenance.maintenance_history(ctx, args.machine_id, args.limit)
    return {
        "machine_id": str(args.machine_id),
        "work_orders": [
            {
                "wo_number": w.wo_number,
                "type": w.type,
                "priority": w.priority,
                "status": w.status,
                "title": w.title,
                "created_at": _iso(w.created_at),
                "completed_at": _iso(w.completed_at),
                "resolution_notes": untrusted(w.resolution_notes),
            }
            for w in rows
        ],
    }


# ------------------------------------------------------------------ proposal tools (✎)


def _evidence(run: RunContext, refs: list[str]) -> list[dict[str, str]]:
    return [
        {"ref": r, "step_id": str(run.evidence[r][0]), "tool_key": run.evidence[r][1]}
        if r in run.evidence
        else {"ref": r}
        for r in refs
    ]


def _origin(run: RunContext) -> AgentOrigin:
    return AgentOrigin(
        run_id=run.run_id, initiating_user_id=run.initiating_user_id, evidence_refs=frozenset(run.evidence)
    )


def _proposal_result(row: Any) -> dict[str, Any]:
    return {
        "approval_request_id": str(row.id),
        "status": row.status,
        "title": row.title,
        "risk_level": row.risk_level,
        "expires_at": _iso(row.expires_at),
        "note": "Pending human approval. Nothing has been executed.",
    }


async def create_maintenance_request(ctx: Ctx, args: WorkOrderProposalArgs, run: RunContext) -> dict[str, Any]:
    row = await approvals.create_request(
        ctx,
        action_type="MAINTENANCE_WORK_ORDER",
        payload={
            "machine_id": str(args.machine_id),
            "type": args.type,
            "priority": args.priority,
            "title": args.title,
            "description": args.description,
        },
        justification=args.justification,
        incident_id=args.incident_id or run.incident_id,
        idempotency_key=run.idempotency_key("create_maintenance_request", args),
        agent=_origin(run),
        evidence=_evidence(run, args.evidence_refs),
    )
    if row.id not in run.approval_request_ids:
        run.approval_request_ids.append(row.id)
    return _proposal_result(row)


async def propose_machine_shutdown(ctx: Ctx, args: ShutdownProposalArgs, run: RunContext) -> dict[str, Any]:
    row = await approvals.create_request(
        ctx,
        action_type="MACHINE_SHUTDOWN",
        payload={"machine_id": str(args.machine_id), "reason": args.reason},
        justification=args.justification,
        incident_id=args.incident_id or run.incident_id,
        idempotency_key=run.idempotency_key("propose_machine_shutdown", args),
        agent=_origin(run),
        evidence=_evidence(run, args.evidence_refs),
    )
    if row.id not in run.approval_request_ids:
        run.approval_request_ids.append(row.id)
    return _proposal_result(row)


TOOLS: list[ToolSpec] = [
    ToolSpec(
        "get_incident",
        "Incident summary: severity, status, affected machines (most anomalies first) and recent anomalies.",
        ("incident:read",),
        IncidentArgs,
        get_incident,
    ),
    ToolSpec(
        "get_machine_status",
        "Machine identity, model operating envelope, and live state (health score, last readings, run state).",
        ("telemetry:read",),
        MachineArgs,
        get_machine_status,
    ),
    ToolSpec(
        "get_machine_anomalies",
        "Anomalies detected on a machine in the look-back window, newest first.",
        ("anomaly:read",),
        AnomalyArgs,
        get_machine_anomalies,
    ),
    ToolSpec(
        "get_machine_history",
        "Summary of one sensor's readings over the look-back window: min/max/mean, trend per hour, recent bins.",
        ("telemetry:read",),
        HistoryArgs,
        get_machine_history,
    ),
    ToolSpec(
        "get_maintenance_history",
        "Recent maintenance work orders for a machine, newest first.",
        ("maintenance_work_order:read",),
        MaintenanceHistoryArgs,
        get_maintenance_history,
    ),
    ToolSpec(
        "create_maintenance_request",
        "Propose a maintenance work order. Creates a PENDING approval request for a maintenance manager; "
        "nothing is executed until a person approves it. Cite evidence_refs from this run.",
        ("approval_request:create", "maintenance_work_order:read"),
        WorkOrderProposalArgs,
        create_maintenance_request,
        side_effect=True,
    ),
    ToolSpec(
        "propose_machine_shutdown",
        "Propose stopping a machine to prevent damage. Creates a PENDING high-risk approval request; only for "
        "CRITICAL conditions with supporting anomalies. Cite evidence_refs from this run.",
        ("approval_request:create", "machine_shutdown:read"),
        ShutdownProposalArgs,
        propose_machine_shutdown,
        side_effect=True,
    ),
]
