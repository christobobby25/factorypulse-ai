"""Event contracts (docs/architecture/04-event-schemas.md).

Pydantic models are the source of truth; JSON Schemas in ``/schemas`` are generated from them
(``fp-schemas export``) and a test fails if the committed files drift.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from factorypulse.core.ids import uuid7

SCHEMA_BASE = "https://schemas.factorypulse.dev/"


class Severity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @property
    def rank(self) -> int:
        return ["LOW", "MEDIUM", "HIGH", "CRITICAL"].index(self.value)


class MachineRunState(StrEnum):
    RUNNING = "RUNNING"
    IDLE = "IDLE"
    STOPPED = "STOPPED"
    FAULT = "FAULT"
    MAINTENANCE = "MAINTENANCE"
    OFFLINE = "OFFLINE"


class ReadingQuality(StrEnum):
    GOOD = "GOOD"
    UNCERTAIN = "UNCERTAIN"
    BAD = "BAD"


class AnomalyType(StrEnum):
    OVERHEATING = "OVERHEATING"
    ABNORMAL_VIBRATION = "ABNORMAL_VIBRATION"
    DEGRADATION = "DEGRADATION"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    FAULT = "FAULT"
    OFFLINE = "OFFLINE"
    THROUGHPUT_DROP = "THROUGHPUT_DROP"


# ---------------------------------------------------------------- telemetry (Event Hubs body)


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    sensor_id: uuid.UUID
    type: Literal["TEMPERATURE", "VIBRATION", "PRESSURE", "RPM", "POWER"]
    value: float
    unit: str = Field(max_length=16)
    quality: ReadingQuality = ReadingQuality.GOOD


class MachineTelemetry(BaseModel):
    """``com.factorypulse.telemetry.machine.v1``: one message per machine per tick."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    TYPE: ClassVar[str] = "com.factorypulse.telemetry.machine.v1"

    event_id: uuid.UUID
    org_id: uuid.UUID
    factory_id: uuid.UUID
    line_id: uuid.UUID
    machine_id: uuid.UUID
    seq: int = Field(ge=0, description="Monotonic per machine: tick index since epoch, so replays dedupe")
    ts: datetime
    state: MachineRunState
    operating_hours: float = Field(ge=0)
    production_count: int = Field(ge=0)
    error_code: str | None = Field(default=None, max_length=32)
    readings: list[Reading] = Field(max_length=32)


# ---------------------------------------------------------------- control-plane payloads (CloudEvent data)


class AnomalyEvidence(BaseModel):
    model_config = ConfigDict(extra="allow")
    sensor_type: str | None = None
    observed: float | None = None
    baseline: float | None = None
    threshold: float | None = None
    zscore: float | None = None
    slope_per_min: float | None = None


class AnomalyDetected(BaseModel):
    """``com.factorypulse.anomaly.detected.v1``"""

    model_config = ConfigDict(extra="forbid")
    anomaly_id: uuid.UUID
    machine_id: uuid.UUID
    line_id: uuid.UUID
    factory_id: uuid.UUID
    detector: str
    anomaly_type: AnomalyType
    severity: Severity
    sensor_type: str | None = None
    window_start: datetime
    window_end: datetime
    evidence: dict[str, Any] = Field(default_factory=dict)
    dedup_key: str
    source_enqueued_at: datetime | None = None


class IncidentChanged(BaseModel):
    """``com.factorypulse.incident.opened.v1`` / ``.updated.v1``"""

    model_config = ConfigDict(extra="forbid")
    incident_id: uuid.UUID
    factory_id: uuid.UUID
    line_id: uuid.UUID | None
    severity: Severity
    status: str
    title: str
    anomaly_ids: list[uuid.UUID]
    machine_ids: list[uuid.UUID]


class AgentTaskRequested(BaseModel):
    """``com.factorypulse.agent.task.requested.v1``: consumed by the agent worker (M3)."""

    model_config = ConfigDict(extra="forbid")
    task_id: uuid.UUID
    incident_id: uuid.UUID | None
    agent_key: str
    trigger: Literal["INCIDENT", "USER", "SCHEDULE"]
    initiating_user_id: uuid.UUID | None = None
    question: str | None = None
    idempotency_key: str


class AgentRunCompleted(BaseModel):
    """``com.factorypulse.agent.run.completed.v1``"""

    model_config = ConfigDict(extra="forbid")
    run_id: uuid.UUID
    agent_key: str
    incident_id: uuid.UUID | None
    status: str
    findings_summary: str | None
    approval_request_ids: list[uuid.UUID]
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float


class ApprovalRequested(BaseModel):
    """``com.factorypulse.approval.requested.v1``"""

    model_config = ConfigDict(extra="forbid")
    approval_request_id: uuid.UUID
    action_type: str
    risk_level: Severity
    scope_path: str
    expires_at: datetime
    proposed_by_agent_run_id: uuid.UUID | None


class ApprovalDecided(BaseModel):
    """``com.factorypulse.approval.decided.v1``"""

    model_config = ConfigDict(extra="forbid")
    approval_request_id: uuid.UUID
    decision: Literal["APPROVE", "REJECT"]
    decided_by_user_id: uuid.UUID
    status_after: str


class ActionExecute(BaseModel):
    """``com.factorypulse.action.execute.v1``: an approved action, queued for the action executor."""

    model_config = ConfigDict(extra="forbid")
    approval_request_id: uuid.UUID
    action_type: str
    payload: dict[str, Any]
    idempotency_key: str


class ActionExecuted(BaseModel):
    """``com.factorypulse.action.executed.v1``"""

    model_config = ConfigDict(extra="forbid")
    approval_request_id: uuid.UUID
    outcome: Literal["EXECUTED", "EXECUTION_FAILED"]
    result_ref: dict[str, str] | None
    error: str | None = None


class BusinessSignal(BaseModel):
    """``com.factorypulse.business.signal.v1`` on ``business-events``: a business fact changed (an inspection was
    recorded, a supplier's status or a stock level changed, a batch completed or an order changed). The correlator's
    business rules re-evaluate the affected factory or line, or every factory the supplier serves when
    ``factory_id`` is absent (M5; ``PRODUCTION_ORDER`` since M9)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["QUALITY_INSPECTION", "SUPPLIER_STATUS", "INVENTORY", "PURCHASE_ORDER", "PRODUCTION_ORDER"]
    entity_id: uuid.UUID
    factory_id: uuid.UUID | None = None
    line_id: uuid.UUID | None = None
    occurred_at: datetime


EVENT_TYPES: dict[str, type[BaseModel]] = {
    "com.factorypulse.telemetry.machine.v1": MachineTelemetry,
    "com.factorypulse.anomaly.detected.v1": AnomalyDetected,
    "com.factorypulse.incident.opened.v1": IncidentChanged,
    "com.factorypulse.incident.updated.v1": IncidentChanged,
    "com.factorypulse.agent.task.requested.v1": AgentTaskRequested,
    "com.factorypulse.agent.run.completed.v1": AgentRunCompleted,
    "com.factorypulse.approval.requested.v1": ApprovalRequested,
    "com.factorypulse.approval.decided.v1": ApprovalDecided,
    "com.factorypulse.action.execute.v1": ActionExecute,
    "com.factorypulse.action.executed.v1": ActionExecuted,
    "com.factorypulse.business.signal.v1": BusinessSignal,
}


# ---------------------------------------------------------------- CloudEvents envelope


class CloudEvent(BaseModel):
    """CloudEvents 1.0, structured JSON mode, with FactoryPulse extension attributes."""

    model_config = ConfigDict(extra="forbid")
    specversion: Literal["1.0"] = "1.0"
    id: uuid.UUID = Field(default_factory=uuid7)
    source: str
    type: str
    time: datetime = Field(default_factory=lambda: datetime.now(UTC))
    subject: str | None = None
    datacontenttype: Literal["application/json"] = "application/json"
    dataschema: str | None = None
    orgid: uuid.UUID
    factoryid: uuid.UUID | None = None
    traceparent: str | None = None
    idempotencykey: str | None = None
    data: dict[str, Any]

    @classmethod
    def wrap(
        cls,
        payload: BaseModel,
        *,
        type: str,
        source: str,
        orgid: uuid.UUID,
        subject: str | None = None,
        factoryid: uuid.UUID | None = None,
        idempotencykey: str | None = None,
        id: uuid.UUID | None = None,
        traceparent: str | None = None,
    ) -> CloudEvent:
        return cls(
            id=id or uuid7(),
            source=source,
            type=type,
            subject=subject,
            dataschema=SCHEMA_BASE + type.removeprefix("com.factorypulse.") + ".json",
            orgid=orgid,
            factoryid=factoryid,
            idempotencykey=idempotencykey,
            traceparent=traceparent,
            data=payload.model_dump(mode="json"),
        )

    def payload(self) -> BaseModel:
        model = EVENT_TYPES.get(self.type)
        if model is None:
            raise ValueError(f"unknown event type {self.type}")
        return model.model_validate(self.data)
