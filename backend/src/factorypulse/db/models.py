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
    scope_path: Mapped[str] = mapped_column(Ltree())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_by: Mapped[uuid.UUID | None]
    version: Mapped[int] = mapped_column(Integer)
