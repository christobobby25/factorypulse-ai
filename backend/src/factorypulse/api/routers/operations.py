"""Operations API: live machine state, telemetry series, anomalies, incidents (M2)."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep, IfMatch
from factorypulse.domain import operations as svc
from factorypulse.domain.operations import (
    AnomalyOut,
    IncidentDetailOut,
    IncidentOut,
    IncidentStatus,
    IncidentUpdate,
    LineHealthOut,
    MachineStateOut,
    TelemetryOut,
)
from factorypulse.events.models import AnomalyType, Severity

router = APIRouter()
Limit = Annotated[int, Query(ge=1, le=200)]
SensorType = Literal["TEMPERATURE", "VIBRATION", "PRESSURE", "RPM", "POWER"]
MachineRunState = Literal["RUNNING", "IDLE", "STOPPED", "FAULT", "MAINTENANCE", "OFFLINE"]


class MachineStatePage(BaseModel):
    items: list[MachineStateOut]
    next_cursor: str | None


class AnomalyPage(BaseModel):
    items: list[AnomalyOut]
    next_cursor: str | None


class IncidentPage(BaseModel):
    items: list[IncidentOut]
    next_cursor: str | None


def _etag(response: Response, version: int) -> None:
    response.headers["ETag"] = f'"{version}"'


@router.get("/machine-states", response_model=MachineStatePage, tags=["telemetry"])
async def list_machine_states(
    ctx: CtxDep,
    factory_id: uuid.UUID | None = None,
    line_id: uuid.UUID | None = None,
    state: MachineRunState | None = None,
    max_health: Annotated[float | None, Query(ge=0, le=100)] = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_machine_states(
        ctx, factory_id=factory_id, line_id=line_id, state=state, max_health=max_health, cursor=cursor, limit=limit
    )


@router.get("/machines/{machine_id}/state", response_model=MachineStateOut, tags=["telemetry"])
async def get_machine_state(ctx: CtxDep, machine_id: uuid.UUID) -> Any:
    return await svc.get_machine_state(ctx, machine_id)


@router.get("/lines/{line_id}/health", response_model=LineHealthOut, tags=["telemetry"])
async def get_line_health(
    ctx: CtxDep,
    line_id: uuid.UUID,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
) -> Any:
    """Per-machine availability (share of messages RUNNING), sensor extremes and anomaly counts over a period
    (default: the last 24 hours), with each machine's live state."""
    return await svc.line_health(ctx, line_id, start=start, end=end)


@router.get("/machines/{machine_id}/telemetry", response_model=TelemetryOut, tags=["telemetry"])
async def get_telemetry(
    ctx: CtxDep,
    machine_id: uuid.UUID,
    sensor_type: SensorType,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    bin_seconds: Annotated[int | None, Query(ge=1, le=86400)] = None,
) -> Any:
    """Aggregated series (avg/min/max/count per bin). Bins of 60 s or more come from the per-minute rollup."""
    return await svc.telemetry_series(
        ctx, machine_id, sensor_type=sensor_type, start=start, end=end, bin_seconds=bin_seconds
    )


@router.get("/anomalies", response_model=AnomalyPage, tags=["anomalies"])
async def list_anomalies(
    ctx: CtxDep,
    factory_id: uuid.UUID | None = None,
    line_id: uuid.UUID | None = None,
    machine_id: uuid.UUID | None = None,
    incident_id: uuid.UUID | None = None,
    status: Literal["OPEN", "ACKNOWLEDGED"] | None = None,
    min_severity: Severity | None = None,
    anomaly_type: AnomalyType | None = None,
    since: datetime | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_anomalies(
        ctx,
        factory_id=factory_id,
        line_id=line_id,
        machine_id=machine_id,
        incident_id=incident_id,
        status=status,
        min_severity=min_severity,
        anomaly_type=anomaly_type,
        since=since,
        cursor=cursor,
        limit=limit,
    )


@router.get("/anomalies/{anomaly_id}", response_model=AnomalyOut, tags=["anomalies"])
async def get_anomaly(ctx: CtxDep, anomaly_id: uuid.UUID) -> Any:
    return await svc.get_anomaly(ctx, anomaly_id)


@router.post("/anomalies/{anomaly_id}/acknowledge", response_model=AnomalyOut, tags=["anomalies"])
async def acknowledge_anomaly(ctx: CtxDep, anomaly_id: uuid.UUID) -> Any:
    return await svc.acknowledge_anomaly(ctx, anomaly_id)


@router.get("/incidents", response_model=IncidentPage, tags=["incidents"])
async def list_incidents(
    ctx: CtxDep,
    factory_id: uuid.UUID | None = None,
    line_id: uuid.UUID | None = None,
    status: IncidentStatus | None = None,
    open_only: bool = False,
    min_severity: Severity | None = None,
    category: Literal["EQUIPMENT", "QUALITY", "SUPPLY", "PRODUCTION"] | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_incidents(
        ctx,
        factory_id=factory_id,
        line_id=line_id,
        status=status,
        open_only=open_only,
        min_severity=min_severity,
        category=category,
        cursor=cursor,
        limit=limit,
    )


@router.get("/incidents/{incident_id}", response_model=IncidentDetailOut, tags=["incidents"])
async def get_incident(ctx: CtxDep, incident_id: uuid.UUID, response: Response) -> Any:
    incident = await svc.get_incident(ctx, incident_id)
    _etag(response, incident.version)
    return incident


@router.patch("/incidents/{incident_id}", response_model=IncidentOut, tags=["incidents"])
async def update_incident(
    ctx: CtxDep, incident_id: uuid.UUID, data: IncidentUpdate, version: IfMatch, response: Response
) -> Any:
    incident = await svc.update_incident(ctx, incident_id, data, version)
    _etag(response, incident.version)
    return incident
