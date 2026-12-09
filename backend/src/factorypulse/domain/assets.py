"""Asset hierarchy: Organization → Factory → Department → Production line → Machine → Sensor (+ machine models).

One generic service handles every kind, so authorization, scoping, auditing, optimistic concurrency and
pagination behave identically everywhere. Kind-specific shape lives in the Pydantic schemas below.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from factorypulse.authz.engine import child_path, org_path
from factorypulse.core.errors import ConflictError, ForbiddenError, NotFoundError, PreconditionFailedError
from factorypulse.core.ids import uuid7
from factorypulse.db.models import Base, Department, Factory, Machine, MachineModel, ProductionLine, Sensor
from factorypulse.domain import audit
from factorypulse.domain.common import (
    Page,
    conflict_from_integrity,
    like_pattern,
    make_page,
    paginate_by_id,
    require,
    scope_filter,
)
from factorypulse.domain.context import Ctx

_TIMEZONES = available_timezones()


# ------------------------------------------------------------------ schemas


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    organization_id: uuid.UUID
    version: int
    created_at: datetime
    updated_at: datetime


Code = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
Name = Field(min_length=1, max_length=200)
Notes = Field(default=None, max_length=4000)


def _check_timezone(v: str | None) -> str | None:
    if v is not None and v not in _TIMEZONES:
        raise ValueError("unknown IANA timezone")
    return v


class FactoryCreate(_In):
    code: str = Code
    name: str = Name
    country: str = Field(pattern=r"^[A-Z]{2}$")
    timezone: str
    notes: str | None = Notes

    _tz = field_validator("timezone")(_check_timezone)


class FactoryUpdate(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    timezone: str | None = None
    notes: str | None = Notes

    _tz = field_validator("timezone")(_check_timezone)


class FactoryOut(_Out):
    code: str
    name: str
    country: str
    timezone: str
    notes: str | None
    archived_at: datetime | None


class DepartmentCreate(_In):
    factory_id: uuid.UUID
    code: str = Code
    name: str = Name
    notes: str | None = Notes


class DepartmentUpdate(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    notes: str | None = Notes


class DepartmentOut(_Out):
    factory_id: uuid.UUID
    code: str
    name: str
    notes: str | None
    archived_at: datetime | None


class LineCreate(_In):
    department_id: uuid.UUID
    code: str = Code
    name: str = Name
    product_family: str | None = Field(default=None, max_length=100)
    target_units_per_hour: int = Field(gt=0, le=1_000_000)
    notes: str | None = Notes


class LineUpdate(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    product_family: str | None = Field(default=None, max_length=100)
    target_units_per_hour: int | None = Field(default=None, gt=0, le=1_000_000)
    notes: str | None = Notes


class LineOut(_Out):
    department_id: uuid.UUID
    code: str
    name: str
    product_family: str | None
    target_units_per_hour: int
    notes: str | None
    archived_at: datetime | None


class MachineType(StrEnum):
    CNC = "CNC"
    PRESS = "PRESS"
    INJECTION_MOLDER = "INJECTION_MOLDER"
    CONVEYOR = "CONVEYOR"
    ROBOT = "ROBOT"
    OVEN = "OVEN"
    PACKAGER = "PACKAGER"


class SensorType(StrEnum):
    TEMPERATURE = "TEMPERATURE"
    VIBRATION = "VIBRATION"
    PRESSURE = "PRESSURE"
    RPM = "RPM"
    POWER = "POWER"


class SensorRange(_In):
    """Operating envelope for one sensor type; detectors (M2) read these thresholds."""

    unit: str = Field(min_length=1, max_length=16)
    nominal: float
    min_warn: float
    max_warn: float
    min_crit: float
    max_crit: float
    max_slope_per_min: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> SensorRange:
        if not (self.min_crit <= self.min_warn <= self.nominal <= self.max_warn <= self.max_crit):
            raise ValueError("expected min_crit <= min_warn <= nominal <= max_warn <= max_crit")
        return self


class MachineModelCreate(_In):
    manufacturer: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=100)
    machine_type: MachineType
    operating_profile: dict[SensorType, SensorRange]


class MachineModelUpdate(_In):
    operating_profile: dict[SensorType, SensorRange] | None = None


class MachineModelOut(_Out):
    manufacturer: str
    model: str
    machine_type: str
    operating_profile: dict[str, Any]


class Criticality(StrEnum):
    A = "A"
    B = "B"
    C = "C"


class MachineCreate(_In):
    line_id: uuid.UUID
    machine_model_id: uuid.UUID
    asset_tag: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    name: str = Name
    line_position: int = Field(gt=0, le=10_000)
    installed_on: date | None = None
    criticality: Criticality = Criticality.B
    notes: str | None = Notes


class MachineUpdate(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    line_position: int | None = Field(default=None, gt=0, le=10_000)
    criticality: Criticality | None = None
    notes: str | None = Notes


class MachineOut(_Out):
    line_id: uuid.UUID
    machine_model_id: uuid.UUID
    asset_tag: str
    name: str
    line_position: int
    installed_on: date | None
    criticality: str
    notes: str | None
    archived_at: datetime | None


class SensorCreate(_In):
    machine_id: uuid.UUID
    sensor_type: SensorType
    ordinal: int = Field(default=1, gt=0, le=100)
    unit: str = Field(min_length=1, max_length=16)
    sample_hz: float = Field(gt=0, le=10_000)
    notes: str | None = Notes


class SensorUpdate(_In):
    unit: str | None = Field(default=None, min_length=1, max_length=16)
    sample_hz: float | None = Field(default=None, gt=0, le=10_000)
    notes: str | None = Notes


class SensorOut(_Out):
    machine_id: uuid.UUID
    sensor_type: str
    ordinal: int
    unit: str
    sample_hz: float
    notes: str | None
    archived_at: datetime | None


# ------------------------------------------------------------------ kind registry


@dataclass(frozen=True)
class AssetKind:
    key: str
    plural: str
    model: type[Base]
    prefix: str
    create_schema: type[_In]
    update_schema: type[_In]
    out_schema: type[_Out]
    parent_field: str | None = None  # None → parent is the organization
    parent_kind: str | None = None
    refs: dict[str, str] = field(default_factory=dict)  # other referenced kinds, e.g. machine_model_id
    search_columns: tuple[str, ...] = ("name",)
    filter_fields: tuple[str, ...] = ()
    archivable: bool = True
    child_kinds: tuple[str, ...] = ()


KINDS: dict[str, AssetKind] = {
    k.key: k
    for k in [
        AssetKind(
            "factory",
            "factories",
            Factory,
            "f",
            FactoryCreate,
            FactoryUpdate,
            FactoryOut,
            search_columns=("name", "code"),
            filter_fields=("country",),
            child_kinds=("department",),
        ),
        AssetKind(
            "department",
            "departments",
            Department,
            "d",
            DepartmentCreate,
            DepartmentUpdate,
            DepartmentOut,
            parent_field="factory_id",
            parent_kind="factory",
            search_columns=("name", "code"),
            child_kinds=("line",),
        ),
        AssetKind(
            "line",
            "lines",
            ProductionLine,
            "l",
            LineCreate,
            LineUpdate,
            LineOut,
            parent_field="department_id",
            parent_kind="department",
            search_columns=("name", "code"),
            filter_fields=("product_family",),
            child_kinds=("machine",),
        ),
        AssetKind(
            "machine_model",
            "machine-models",
            MachineModel,
            "mm",
            MachineModelCreate,
            MachineModelUpdate,
            MachineModelOut,
            search_columns=("manufacturer", "model"),
            filter_fields=("machine_type",),
            archivable=False,
        ),
        AssetKind(
            "machine",
            "machines",
            Machine,
            "m",
            MachineCreate,
            MachineUpdate,
            MachineOut,
            parent_field="line_id",
            parent_kind="line",
            refs={"machine_model_id": "machine_model"},
            search_columns=("name", "asset_tag"),
            filter_fields=("criticality", "machine_model_id"),
            child_kinds=("sensor",),
        ),
        AssetKind(
            "sensor",
            "sensors",
            Sensor,
            "s",
            SensorCreate,
            SensorUpdate,
            SensorOut,
            parent_field="machine_id",
            parent_kind="machine",
            search_columns=("sensor_type", "unit"),
            filter_fields=("sensor_type",),
        ),
    ]
}

# Filters on ancestors of any depth, resolved through scope paths (e.g. machines?factory_id=…).
ANCESTOR_FILTERS = {
    "factory_id": "factory",
    "department_id": "department",
    "line_id": "line",
    "machine_id": "machine",
}


# ------------------------------------------------------------------ service


async def _load(ctx: Ctx, kind: AssetKind, ident: uuid.UUID) -> Any:
    """Fetch a row the principal may read. Rows in other tenants (RLS) or outside scope are both 404."""
    model: Any = kind.model
    row = (await ctx.session.execute(select(model).where(model.id == ident))).scalar_one_or_none()
    if row is None or not ctx.principal.can_see("asset:read", row.scope_path):
        raise NotFoundError(f"{kind.key.replace('_', ' ').capitalize()} not found")
    return row


async def list_assets(
    ctx: Ctx,
    kind: AssetKind,
    *,
    filters: dict[str, Any],
    q: str | None,
    include_archived: bool,
    cursor: str | None,
    limit: int,
) -> Page[Any]:
    model: Any = kind.model
    stmt = select(model)
    predicate = scope_filter(model.scope_path, ctx.principal.allowed_paths("asset:read"), include_ancestors=True)
    if predicate is not None:
        stmt = stmt.where(predicate)
    for name, value in filters.items():
        if value is None:
            continue
        if name in kind.filter_fields or name == kind.parent_field:
            stmt = stmt.where(getattr(model, name) == value)
        elif name in ANCESTOR_FILTERS:
            ancestor = await _load(ctx, KINDS[ANCESTOR_FILTERS[name]], value)
            stmt = stmt.where(model.scope_path.op("<@")(ancestor.scope_path))
    if q:
        pattern = like_pattern(q)
        stmt = stmt.where(or_(*(getattr(model, c).ilike(pattern) for c in kind.search_columns)))
    if kind.archivable and not include_archived:
        stmt = stmt.where(model.archived_at.is_(None))
    rows = list((await ctx.session.execute(paginate_by_id(stmt, model.id, cursor, limit))).scalars())
    return make_page(rows, limit, lambda r: r.id)


async def get_asset(ctx: Ctx, kind: AssetKind, ident: uuid.UUID) -> Any:
    return await _load(ctx, kind, ident)


async def create_asset(ctx: Ctx, kind: AssetKind, data: _In) -> Any:
    values = data.model_dump(mode="json" if kind.key == "machine_model" else "python")
    ident = uuid7()
    if kind.parent_field:
        parent = await _load(ctx, KINDS[kind.parent_kind or ""], values[kind.parent_field])
        if getattr(parent, "archived_at", None) is not None:
            raise ConflictError(f"Cannot add to an archived {kind.parent_kind}")
        path = child_path(parent.scope_path, kind.prefix, ident)
    else:
        path = child_path(org_path(ctx.org_id), kind.prefix, ident)
    for ref_field, ref_kind in kind.refs.items():
        await _load(ctx, KINDS[ref_kind], values[ref_field])
    await require(ctx, "asset:create", path, kind.key, None)

    row = kind.model(
        id=ident,
        organization_id=ctx.org_id,
        scope_path=path,
        created_by=ctx.principal.user_id,
        updated_by=ctx.principal.user_id,
        **values,
    )
    ctx.session.add(row)
    try:
        await ctx.session.flush()
    except IntegrityError as exc:
        raise conflict_from_integrity(exc, kind.key.replace("_", " ")) from exc
    await audit.record(ctx, f"{kind.key}.create", kind.key, ident, details={"after": data.model_dump(mode="json")})
    await ctx.session.refresh(row)
    return row


async def update_asset(ctx: Ctx, kind: AssetKind, ident: uuid.UUID, data: _In, if_match: int) -> Any:
    row = await _load(ctx, kind, ident)
    await require(ctx, "asset:update", row.scope_path, kind.key, ident)
    changes = data.model_dump(exclude_unset=True, mode="json" if kind.key == "machine_model" else "python")
    allowed = ctx.principal.field_restriction("asset:update", row.scope_path)
    if allowed is not None and not set(changes) <= allowed:
        await audit.record_denial(ctx, "asset:update", kind.key, ident)
        raise ForbiddenError(f"You may only change: {', '.join(sorted(allowed)) or 'nothing'}")
    if row.version != if_match:
        raise PreconditionFailedError(f"Current version is {row.version}")
    before = {k: _jsonable(getattr(row, k)) for k in changes}
    for key, value in changes.items():
        setattr(row, key, value)
    row.version += 1
    row.updated_by = ctx.principal.user_id
    row.updated_at = func.now()
    try:
        await ctx.session.flush()
    except IntegrityError as exc:
        raise conflict_from_integrity(exc, kind.key.replace("_", " ")) from exc
    await audit.record(
        ctx,
        f"{kind.key}.update",
        kind.key,
        ident,
        details={"before": before, "after": {k: _jsonable(v) for k, v in changes.items()}},
    )
    await ctx.session.refresh(row)
    return row


async def archive_asset(ctx: Ctx, kind: AssetKind, ident: uuid.UUID, if_match: int) -> Any:
    if not kind.archivable:
        raise ConflictError(f"{kind.key} cannot be archived")
    row = await _load(ctx, kind, ident)
    await require(ctx, "asset:delete", row.scope_path, kind.key, ident)
    if row.version != if_match:
        raise PreconditionFailedError(f"Current version is {row.version}")
    for child_key in kind.child_kinds:
        child: Any = KINDS[child_key].model
        active = await ctx.session.scalar(
            select(func.count())
            .select_from(child)
            .where(getattr(child, KINDS[child_key].parent_field or "") == ident, child.archived_at.is_(None))
        )
        if active:
            raise ConflictError(f"Archive its {active} active {KINDS[child_key].plural} first")
    row.archived_at = func.now()
    row.version += 1
    row.updated_by = ctx.principal.user_id
    await ctx.session.flush()
    await audit.record(ctx, f"{kind.key}.archive", kind.key, ident)
    await ctx.session.refresh(row)
    return row


def _jsonable(value: Any) -> Any:
    if isinstance(value, uuid.UUID | date | datetime):
        return str(value)
    if isinstance(value, StrEnum):
        return value.value
    return value
