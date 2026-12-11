"""SQLAlchemy models. The schema itself is defined by hand-written Alembic migrations (``migrations/``);
these mappings mirror it. RLS policies, grants and triggers live only in migrations."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from factorypulse.core.ids import uuid7


class Ltree(UserDefinedType[str]):
    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "ltree"


class Base(DeclarativeBase):
    type_annotation_map = {uuid.UUID: UUID(as_uuid=True), dict[str, Any]: JSONB}


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid7)


class TimestampedMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    created_by: Mapped[uuid.UUID | None]
    updated_by: Mapped[uuid.UUID | None]
    version: Mapped[int] = mapped_column(Integer, default=1)


# ---------------------------------------------------------------- tenancy & identity


class Organization(TimestampedMixin, Base):
    __tablename__ = "organizations"
    id: Mapped[uuid.UUID] = _pk()
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    is_platform_operator: Mapped[bool] = mapped_column(Boolean, default=False)
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    scope_path: Mapped[str] = mapped_column(Ltree())


class User(TimestampedMixin, Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("organizations.id"))
    entra_object_id: Mapped[uuid.UUID] = mapped_column(unique=True)
    email: Mapped[str] = mapped_column(String(320))
    display_name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE")
    is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False)


class Role(Base):
    __tablename__ = "roles"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    platform_only: Mapped[bool] = mapped_column(Boolean, default=False)
    scope_types: Mapped[list[str]] = mapped_column(JSONB)


class Permission(Base):
    __tablename__ = "permissions"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    resource: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(16))


class RolePermission(Base):
    __tablename__ = "role_permissions"
    role_key: Mapped[str] = mapped_column(ForeignKey("roles.key"), primary_key=True)
    permission_key: Mapped[str] = mapped_column(ForeignKey("permissions.key"), primary_key=True)


class RoleAssignment(Base):
    __tablename__ = "role_assignments"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    user_id: Mapped[uuid.UUID]
    role_key: Mapped[str] = mapped_column(ForeignKey("roles.key"))
    scope_type: Mapped[str] = mapped_column(String(16))
    scope_id: Mapped[uuid.UUID]
    scope_path: Mapped[str] = mapped_column(Ltree())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[uuid.UUID | None]


# ---------------------------------------------------------------- asset hierarchy


class Factory(TimestampedMixin, Base):
    __tablename__ = "factories"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    code: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str] = mapped_column(String(2))
    timezone: Mapped[str] = mapped_column(String(64))
    notes: Mapped[str | None] = mapped_column(Text)
    scope_path: Mapped[str] = mapped_column(Ltree())
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Department(TimestampedMixin, Base):
    __tablename__ = "departments"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    factory_id: Mapped[uuid.UUID]
    code: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    scope_path: Mapped[str] = mapped_column(Ltree())
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProductionLine(TimestampedMixin, Base):
    __tablename__ = "production_lines"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    department_id: Mapped[uuid.UUID]
    code: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(200))
    product_family: Mapped[str | None] = mapped_column(String(100))
    target_units_per_hour: Mapped[int] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    scope_path: Mapped[str] = mapped_column(Ltree())
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MachineModel(TimestampedMixin, Base):
    __tablename__ = "machine_models"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    manufacturer: Mapped[str] = mapped_column(String(100))
    model: Mapped[str] = mapped_column(String(100))
    machine_type: Mapped[str] = mapped_column(String(32))
    operating_profile: Mapped[dict[str, Any]] = mapped_column(default=dict)
    scope_path: Mapped[str] = mapped_column(Ltree())


class Machine(TimestampedMixin, Base):
    __tablename__ = "machines"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    line_id: Mapped[uuid.UUID]
    machine_model_id: Mapped[uuid.UUID]
    asset_tag: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    line_position: Mapped[int] = mapped_column(Integer)
    installed_on: Mapped[date | None] = mapped_column(Date)
    criticality: Mapped[str] = mapped_column(String(1), default="B")
    notes: Mapped[str | None] = mapped_column(Text)
    scope_path: Mapped[str] = mapped_column(Ltree())
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Sensor(TimestampedMixin, Base):
    __tablename__ = "sensors"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    machine_id: Mapped[uuid.UUID]
    sensor_type: Mapped[str] = mapped_column(String(16))
    ordinal: Mapped[int] = mapped_column(Integer, default=1)
    unit: Mapped[str] = mapped_column(String(16))
    sample_hz: Mapped[float] = mapped_column(Numeric(8, 3))
    notes: Mapped[str | None] = mapped_column(Text)
    scope_path: Mapped[str] = mapped_column(Ltree())
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EquipmentRelationship(Base):
    __tablename__ = "equipment_relationships"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    source_machine_id: Mapped[uuid.UUID]
    target_machine_id: Mapped[uuid.UUID]
    relation: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ---------------------------------------------------------------- audit


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    organization_id: Mapped[uuid.UUID]
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_type: Mapped[str] = mapped_column(String(20))
    actor_id: Mapped[uuid.UUID | None]
    action: Mapped[str] = mapped_column(String(100))
    resource_type: Mapped[str] = mapped_column(String(64))
    resource_id: Mapped[uuid.UUID | None]
    outcome: Mapped[str] = mapped_column(String(16))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)
    request_id: Mapped[str | None] = mapped_column(String(64))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    prev_hash: Mapped[bytes | None] = mapped_column(LargeBinary)
    hash: Mapped[bytes] = mapped_column(LargeBinary)


# ---------------------------------------------------------------- operations (M2)


class MachineState(Base):
    __tablename__ = "machine_state"
    machine_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID]
    state: Mapped[str] = mapped_column(String(16))
    last_readings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    health_score: Mapped[float] = mapped_column(Numeric(5, 1, asdecimal=False))
    active_anomalies: Mapped[int] = mapped_column(Integer)
    operating_hours: Mapped[float | None] = mapped_column(Numeric(12, 3, asdecimal=False))
    production_count: Mapped[int | None] = mapped_column(BigInteger)
    last_error_code: Mapped[str | None] = mapped_column(String(32))
    last_seq: Mapped[int] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MachineAnomaly(Base):
    __tablename__ = "machine_anomalies"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID]
    machine_id: Mapped[uuid.UUID]
    line_id: Mapped[uuid.UUID]
    factory_id: Mapped[uuid.UUID]
    incident_id: Mapped[uuid.UUID | None]
    detector: Mapped[str] = mapped_column(String(40))
    anomaly_type: Mapped[str] = mapped_column(String(40))
    severity: Mapped[str] = mapped_column(String(10))
    sensor_type: Mapped[str | None] = mapped_column(String(16))
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    evidence: Mapped[dict[str, Any]] = mapped_column(default=dict)
    dedup_key: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(16))
    acknowledged_by: Mapped[uuid.UUID | None]
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    source_enqueued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scope_path: Mapped[str] = mapped_column(Ltree())


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    organization_id: Mapped[uuid.UUID]
    factory_id: Mapped[uuid.UUID]
    line_id: Mapped[uuid.UUID | None]
    correlation_key: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(16))
    severity: Mapped[str] = mapped_column(String(10))
    anomaly_types: Mapped[list[str]] = mapped_column(ARRAY(Text))
    machine_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(UUID(as_uuid=True)))
    anomaly_count: Mapped[int] = mapped_column(Integer)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_anomaly_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_note: Mapped[str | None] = mapped_column(Text)
    last_agent_task_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    category: Mapped[str] = mapped_column(String(10), default="EQUIPMENT")
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    scope_path: Mapped[str] = mapped_column(Ltree())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_by: Mapped[uuid.UUID | None]
    version: Mapped[int] = mapped_column(Integer)


# ---------------------------------------------------------------- agents, approvals, maintenance (M3)


class AgentDefinition(Base):
    __tablename__ = "agent_definitions"
    id: Mapped[uuid.UUID] = _pk()
    agent_key: Mapped[str] = mapped_column(String(40))
    version: Mapped[str] = mapped_column(String(20))
    model_deployment: Mapped[str] = mapped_column(String(120))
    prompt_sha256: Mapped[str] = mapped_column(String(64))
    tool_keys: Mapped[list[str]] = mapped_column(ARRAY(Text))
    limits: Mapped[dict[str, Any]]
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentPrincipal(Base):
    __tablename__ = "agent_principals"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    agent_key: Mapped[str] = mapped_column(String(40))
    display_name: Mapped[str] = mapped_column(String(200))
    allowed_permissions: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentRun(Base):
    __tablename__ = "agent_runs"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    agent_definition_id: Mapped[uuid.UUID]
    agent_key: Mapped[str] = mapped_column(String(40))
    parent_run_id: Mapped[uuid.UUID | None]
    incident_id: Mapped[uuid.UUID | None]
    trigger: Mapped[str] = mapped_column(String(10))
    initiated_by_user_id: Mapped[uuid.UUID | None]
    agent_principal_id: Mapped[uuid.UUID | None]
    status: Mapped[str] = mapped_column(String(16), default="QUEUED")
    idempotency_key: Mapped[str] = mapped_column(String(200))
    input: Mapped[dict[str, Any]] = mapped_column(default=dict)
    output: Mapped[dict[str, Any] | None]
    error: Mapped[str | None] = mapped_column(Text)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Numeric(12, 6, asdecimal=False), default=0)
    step_count: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    traceparent: Mapped[str | None] = mapped_column(String(55))
    scope_path: Mapped[str] = mapped_column(Ltree())
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    version: Mapped[int] = mapped_column(Integer, default=1)


class AgentStep(Base):
    __tablename__ = "agent_steps"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    agent_run_id: Mapped[uuid.UUID]
    attempt: Mapped[int] = mapped_column(Integer)
    seq: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(12))
    tool_key: Mapped[str | None] = mapped_column(String(60))
    tool_call_id: Mapped[str | None] = mapped_column(String(80))
    arguments: Mapped[dict[str, Any] | None]
    result_summary: Mapped[dict[str, Any] | None]
    authz_decision: Mapped[str | None] = mapped_column(String(5))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(120))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    action_type: Mapped[str] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(300))
    scope_path: Mapped[str] = mapped_column(Ltree())
    machine_id: Mapped[uuid.UUID | None]
    target_type: Mapped[str] = mapped_column(String(20))
    target_id: Mapped[uuid.UUID]
    amount: Mapped[float | None] = mapped_column(Numeric(14, 2, asdecimal=False))
    policy: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    incident_id: Mapped[uuid.UUID | None]
    payload: Mapped[dict[str, Any]]
    status: Mapped[str] = mapped_column(String(18), default="PENDING")
    risk_level: Mapped[str] = mapped_column(String(10))
    required_approvals: Mapped[int] = mapped_column(Integer, default=1)
    requested_by_user_id: Mapped[uuid.UUID | None]
    proposed_by_agent_run_id: Mapped[uuid.UUID | None]
    initiating_user_id: Mapped[uuid.UUID | None]
    justification: Mapped[str] = mapped_column(Text)
    evidence: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(String(300))
    traceparent: Mapped[str | None] = mapped_column(String(55))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    execution_result: Mapped[dict[str, Any] | None]
    execution_attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    version: Mapped[int] = mapped_column(Integer, default=1)


class ApprovalDecision(Base):
    __tablename__ = "approval_decisions"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    approval_request_id: Mapped[uuid.UUID]
    decided_by_user_id: Mapped[uuid.UUID]
    decision: Mapped[str] = mapped_column(String(8))
    comment: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Technician(TimestampedMixin, Base):
    __tablename__ = "technicians"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    user_id: Mapped[uuid.UUID | None]
    factory_id: Mapped[uuid.UUID]
    name: Mapped[str] = mapped_column(String(200))
    skills: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    shift: Mapped[str] = mapped_column(String(10), default="DAY")
    available: Mapped[bool] = mapped_column(Boolean, default=True)
    scope_path: Mapped[str] = mapped_column(Ltree())


class WorkOrder(TimestampedMixin, Base):
    __tablename__ = "maintenance_work_orders"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    wo_number: Mapped[str] = mapped_column(String(20))
    machine_id: Mapped[uuid.UUID]
    incident_id: Mapped[uuid.UUID | None]
    approval_request_id: Mapped[uuid.UUID | None]
    assigned_technician_id: Mapped[uuid.UUID | None]
    type: Mapped[str] = mapped_column(String(12))
    priority: Mapped[str] = mapped_column(String(2))
    status: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_notes: Mapped[str | None] = mapped_column(Text)
    labor_hours: Mapped[float | None] = mapped_column(Numeric(6, 2, asdecimal=False))
    scope_path: Mapped[str] = mapped_column(Ltree())


class MachineShutdown(Base):
    __tablename__ = "machine_shutdowns"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    machine_id: Mapped[uuid.UUID]
    incident_id: Mapped[uuid.UUID | None]
    approval_request_id: Mapped[uuid.UUID]
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="ORDERED")
    ordered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    scope_path: Mapped[str] = mapped_column(Ltree())


# ---------------------------------------------------------------- operations domains (M5)
# Quantities and money are NUMERIC in the database (exact); they map to float here because every value is
# bounded and rounded to the column's scale on write, and the API serialises them as JSON numbers anyway.


def _num(precision: int, scale: int) -> Any:
    return mapped_column(Numeric(precision, scale, asdecimal=False))


class Supplier(TimestampedMixin, Base):
    __tablename__ = "suppliers"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    code: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str] = mapped_column(String(2))
    status: Mapped[str] = mapped_column(String(10), default="ACTIVE")
    on_time_delivery_rate: Mapped[float] = _num(5, 4)
    quality_rating: Mapped[float] = _num(3, 2)
    lead_time_days: Mapped[int] = mapped_column(Integer)
    status_note: Mapped[str | None] = mapped_column(Text)
    scope_path: Mapped[str] = mapped_column(Ltree())


class InventoryItem(TimestampedMixin, Base):
    __tablename__ = "inventory_items"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    factory_id: Mapped[uuid.UUID]
    sku: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(String(300))
    item_type: Mapped[str] = mapped_column(String(14))
    unit: Mapped[str] = mapped_column(String(10))
    unit_cost: Mapped[float] = _num(12, 2)
    quantity_on_hand: Mapped[float] = _num(14, 3)
    quantity_reserved: Mapped[float] = _num(14, 3)
    reorder_point: Mapped[float] = _num(14, 3)
    safety_stock: Mapped[float] = _num(14, 3)
    daily_usage: Mapped[float] = _num(14, 3)
    preferred_supplier_id: Mapped[uuid.UUID | None]
    scope_path: Mapped[str] = mapped_column(Ltree())


class MaterialLot(Base):
    __tablename__ = "material_lots"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    inventory_item_id: Mapped[uuid.UUID]
    supplier_id: Mapped[uuid.UUID | None]
    lot_number: Mapped[str] = mapped_column(String(40))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    quantity_received: Mapped[float] = _num(14, 3)
    scope_path: Mapped[str] = mapped_column(Ltree())


class PurchaseOrder(TimestampedMixin, Base):
    __tablename__ = "purchase_orders"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    po_number: Mapped[str] = mapped_column(String(20))
    supplier_id: Mapped[uuid.UUID]
    factory_id: Mapped[uuid.UUID]
    approval_request_id: Mapped[uuid.UUID | None]
    status: Mapped[str] = mapped_column(String(20))
    total_amount: Mapped[float] = _num(14, 2)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    expected_delivery: Mapped[date | None] = mapped_column(Date)
    promised_delivery: Mapped[date | None] = mapped_column(Date)
    scope_path: Mapped[str] = mapped_column(Ltree())


class PurchaseOrderLine(Base):
    __tablename__ = "purchase_order_lines"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    purchase_order_id: Mapped[uuid.UUID]
    inventory_item_id: Mapped[uuid.UUID]
    quantity: Mapped[float] = _num(14, 3)
    unit_price: Mapped[float] = _num(12, 2)
    quantity_received: Mapped[float] = mapped_column(Numeric(14, 3, asdecimal=False), default=0)
    scope_path: Mapped[str] = mapped_column(Ltree())


class InventoryMovement(Base):
    __tablename__ = "inventory_movements"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    inventory_item_id: Mapped[uuid.UUID]
    lot_id: Mapped[uuid.UUID | None]
    movement_type: Mapped[str] = mapped_column(String(10))
    quantity_delta: Mapped[float] = _num(14, 3)
    quantity_after: Mapped[float] = _num(14, 3)
    reference_type: Mapped[str | None] = mapped_column(String(30))
    reference_id: Mapped[uuid.UUID | None]
    approval_request_id: Mapped[uuid.UUID | None]
    reason: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[uuid.UUID | None]
    scope_path: Mapped[str] = mapped_column(Ltree())


class ProductionOrder(TimestampedMixin, Base):
    __tablename__ = "production_orders"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    order_number: Mapped[str] = mapped_column(String(20))
    line_id: Mapped[uuid.UUID]
    sku: Mapped[str] = mapped_column(String(40))
    quantity_planned: Mapped[int] = mapped_column(Integer)
    quantity_completed: Mapped[int] = mapped_column(Integer, default=0)
    planned_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    planned_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(12))
    priority: Mapped[int] = mapped_column(Integer, default=3)
    scope_path: Mapped[str] = mapped_column(Ltree())


class ProductionBatch(Base):
    __tablename__ = "production_batches"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    production_order_id: Mapped[uuid.UUID]
    line_id: Mapped[uuid.UUID]
    batch_number: Mapped[str] = mapped_column(String(30))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    units_produced: Mapped[int] = mapped_column(Integer, default=0)
    units_scrapped: Mapped[int] = mapped_column(Integer, default=0)
    scope_path: Mapped[str] = mapped_column(Ltree())


class BatchMaterialLot(Base):
    __tablename__ = "batch_material_lots"
    organization_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    batch_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    lot_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    quantity: Mapped[float] = _num(14, 3)


class ProductionMetric(Base):
    __tablename__ = "production_metrics"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    line_id: Mapped[uuid.UUID]
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    granularity: Mapped[str] = mapped_column(String(5))
    units_produced: Mapped[int] = mapped_column(Integer)
    units_target: Mapped[int] = mapped_column(Integer)
    units_scrapped: Mapped[int] = mapped_column(Integer, default=0)
    availability: Mapped[float | None] = _num(5, 4)
    performance: Mapped[float | None] = _num(5, 4)
    quality: Mapped[float | None] = _num(5, 4)
    oee: Mapped[float | None] = _num(5, 4)
    downtime_minutes: Mapped[int] = mapped_column(Integer, default=0)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    scope_path: Mapped[str] = mapped_column(Ltree())


class QualityInspection(TimestampedMixin, Base):
    __tablename__ = "quality_inspections"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    batch_id: Mapped[uuid.UUID]
    line_id: Mapped[uuid.UUID]
    inspector_user_id: Mapped[uuid.UUID | None]
    inspection_type: Mapped[str] = mapped_column(String(12))
    sample_size: Mapped[int] = mapped_column(Integer)
    defective_units: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[str] = mapped_column(String(11))
    inspected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    scope_path: Mapped[str] = mapped_column(Ltree())


class Defect(Base):
    __tablename__ = "defects"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    inspection_id: Mapped[uuid.UUID]
    line_id: Mapped[uuid.UUID]
    machine_id: Mapped[uuid.UUID | None]
    lot_id: Mapped[uuid.UUID | None]
    defect_code: Mapped[str] = mapped_column(String(20))
    category: Mapped[str] = mapped_column(String(14))
    severity: Mapped[str] = mapped_column(String(8))
    quantity: Mapped[int] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[uuid.UUID | None]
    scope_path: Mapped[str] = mapped_column(Ltree())


class IntegrationEvent(Base):
    __tablename__ = "integration_events"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    source: Mapped[str] = mapped_column(String(10))
    external_id: Mapped[str] = mapped_column(String(100))
    event_type: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]]
    result: Mapped[dict[str, Any] | None]
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KnowledgeDocument(Base):
    """Manuals, SOPs and troubleshooting guides for ``search_knowledge`` (doc 06 §6). The full-text vector
    (``tsv``) is a generated column, not mapped."""

    __tablename__ = "knowledge_documents"
    id: Mapped[uuid.UUID] = _pk()
    organization_id: Mapped[uuid.UUID]
    doc_type: Mapped[str] = mapped_column(String(16))
    machine_type: Mapped[str | None] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(300))
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(200))
    scope_path: Mapped[str] = mapped_column(Ltree())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
