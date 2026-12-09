"""Deterministic synthetic tenant generator.

The same ``(profile, seed)`` always produces identical ids and rows (UUIDv5 keyed by seed + natural key), so
tests, demos and the M2 telemetry simulator can rely on stable identifiers.
"""

from __future__ import annotations

import json
import random
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, insert, text

from factorypulse.authz.engine import child_path, org_path
from factorypulse.db.models import (
    Department,
    EquipmentRelationship,
    Factory,
    Machine,
    MachineModel,
    Organization,
    ProductionLine,
    RoleAssignment,
    Sensor,
    Technician,
    User,
)
from factorypulse.seed.catalog import (
    DEMO_ROLES,
    DEPARTMENTS,
    LINE_LAYOUTS,
    MACHINE_MODELS,
    ORGS,
    SENSOR_SPECS,
    TECHNICIANS,
)

NAMESPACE = uuid.UUID("6f6b1c1e-3d4a-5b8e-9c2f-0a1b2c3d4e5f")
SENSOR_UNITS = {"TEMPERATURE": "degC", "VIBRATION": "mm/s", "PRESSURE": "bar", "RPM": "rpm", "POWER": "kW"}


@dataclass(frozen=True)
class Profile:
    name: str
    factories_per_org: tuple[int, ...]
    lines_per_factory: int
    machines_per_line: int = 10

    @property
    def totals(self) -> dict[str, int]:
        factories = sum(self.factories_per_org)
        lines = factories * self.lines_per_factory
        machines = lines * self.machines_per_line
        return {
            "organizations": len(self.factories_per_org),
            "factories": factories,
            "lines": lines,
            "machines": machines,
            "sensors": machines * len(SENSOR_SPECS),
        }


PROFILES = {
    "small": Profile("small", (2, 1), lines_per_factory=4),
    "medium": Profile("medium", (4, 3, 3), lines_per_factory=10),
    "large": Profile("large", (20, 15, 15), lines_per_factory=10),
}


@dataclass
class SeedResult:
    profile: str
    seed: int
    counts: dict[str, int] = field(default_factory=dict)
    demo_users: list[dict[str, Any]] = field(default_factory=list)


class _Ids:
    def __init__(self, seed: int) -> None:
        self.seed = seed

    def __call__(self, *parts: object) -> uuid.UUID:
        return uuid.uuid5(NAMESPACE, ":".join([str(self.seed), *map(str, parts)]))


def _insert(conn: Connection, model: Any, rows: list[dict[str, Any]], chunk: int = 5000) -> None:
    for i in range(0, len(rows), chunk):
        conn.execute(insert(model), rows[i : i + chunk])


def seed_database(conn: Connection, profile: Profile, seed: int = 42) -> SeedResult:
    """Insert one complete synthetic dataset. Caller owns the transaction. Runs as the schema owner, setting
    tenant context per organization so it also works where the owner is subject to FORCE RLS."""
    ids = _Ids(seed)
    rng = random.Random(seed)  # noqa: S311 - deterministic synthetic data, not security-relevant
    result = SeedResult(profile=profile.name, seed=seed)
    counts = dict.fromkeys(
        (
            "organizations",
            "factories",
            "departments",
            "lines",
            "machine_models",
            "machines",
            "sensors",
            "relationships",
            "users",
            "role_assignments",
            "technicians",
        ),
        0,
    )

    def ctx(org_id: uuid.UUID, platform: bool = False) -> None:
        conn.execute(
            text("SELECT set_config('app.org_id', :o, true), set_config('app.is_platform_admin', :p, true)"),
            {"o": str(org_id), "p": "true" if platform else "false"},
        )

    # ---- platform operator organization + platform admin
    platform_id = ids("org", "platform")
    ctx(platform_id, platform=True)
    _insert(
        conn,
        Organization,
        [
            {
                "id": platform_id,
                "slug": "factorypulse-platform",
                "name": "FactoryPulse Platform",
                "is_platform_operator": True,
                "scope_path": org_path(platform_id),
                "settings": {},
            }
        ],
    )
    admin = {
        "id": ids("user", "platform-admin"),
        "organization_id": platform_id,
        "entra_object_id": ids("oid", "platform-admin"),
        "email": "platform.admin@factorypulse.example",
        "display_name": "Platform Admin",
        "is_platform_admin": True,
    }
    _insert(conn, User, [admin])
    result.demo_users.append(
        {
            "org": "factorypulse-platform",
            "role": "platform_admin",
            "scope": "platform",
            "user_id": str(admin["id"]),
            "oid": str(admin["entra_object_id"]),
            "email": admin["email"],
            "name": admin["display_name"],
        }
    )

    for org_index, n_factories in enumerate(profile.factories_per_org):
        spec = ORGS[org_index]
        org_id = ids("org", spec["slug"])
        opath = org_path(org_id)
        ctx(org_id)
        _insert(
            conn,
            Organization,
            [
                {
                    "id": org_id,
                    "slug": spec["slug"],
                    "name": spec["name"],
                    "scope_path": opath,
                    "settings": {
                        "timezone": spec["sites"][0][1],
                        "purchase_approval_limits": {"supply_chain_manager": 25000, "plant_manager": 250000},
                        "agent_budgets": {"runs_per_hour": 20, "tokens_per_day": 2_000_000},
                    },
                }
            ],
        )
        counts["organizations"] += 1

        models = []
        model_ids: dict[str, uuid.UUID] = {}
        for m in MACHINE_MODELS:
            mid = ids(spec["slug"], "model", m["machine_type"])
            model_ids[m["machine_type"]] = mid
            models.append({**m, "id": mid, "organization_id": org_id, "scope_path": child_path(opath, "mm", mid)})
        _insert(conn, MachineModel, models)
        counts["machine_models"] += len(models)

        factories, departments, lines, machines, sensors, rels = [], [], [], [], [], []
        factory_ids: list[uuid.UUID] = []
        line_ids: dict[tuple[int, int], uuid.UUID] = {}
        for f in range(n_factories):
            country, tz, city = spec["sites"][f % len(spec["sites"])]
            suffix = "" if f < len(spec["sites"]) else f" {f // len(spec['sites']) + 1}"
            fid = ids(spec["slug"], "factory", f)
            fpath = child_path(opath, "f", fid)
            factory_ids.append(fid)
            factories.append(
                {
                    "id": fid,
                    "organization_id": org_id,
                    "code": f"{city[:3].upper()}{f + 1:02d}",
                    "name": f"{city}{suffix} Plant",
                    "country": country,
                    "timezone": tz,
                    "scope_path": fpath,
                }
            )
            dept_paths = []
            for d, (dcode, dname) in enumerate(DEPARTMENTS):
                did = ids(spec["slug"], "dept", f, d)
                dpath = child_path(fpath, "d", did)
                dept_paths.append((did, dpath))
                departments.append(
                    {
                        "id": did,
                        "organization_id": org_id,
                        "factory_id": fid,
                        "code": dcode,
                        "name": dname,
                        "scope_path": dpath,
                    }
                )
            families = list(LINE_LAYOUTS)
            for li in range(profile.lines_per_factory):
                did, dpath = dept_paths[li % len(dept_paths)]
                family = families[(f + li) % len(families)]
                lid = ids(spec["slug"], "line", f, li)
                lpath = child_path(dpath, "l", lid)
                line_ids[(f, li)] = lid
                lines.append(
                    {
                        "id": lid,
                        "organization_id": org_id,
                        "department_id": did,
                        "code": f"L{li + 1:02d}",
                        "name": f"Line {li + 1} — {family}",
                        "product_family": family,
                        "target_units_per_hour": rng.choice([120, 150, 180, 240]),
                        "scope_path": lpath,
                    }
                )
                layout = LINE_LAYOUTS[family]
                prev_mid: uuid.UUID | None = None
                for pos in range(profile.machines_per_line):
                    mtype = layout[pos % len(layout)]
                    mid = ids(spec["slug"], "machine", f, li, pos)
                    mpath = child_path(lpath, "m", mid)
                    machines.append(
                        {
                            "id": mid,
                            "organization_id": org_id,
                            "line_id": lid,
                            "machine_model_id": model_ids[mtype],
                            "asset_tag": f"{factories[-1]['code']}-{li + 1:02d}-{pos + 1:02d}",
                            "name": f"{mtype.replace('_', ' ').title()} {pos + 1}",
                            "line_position": pos + 1,
                            "installed_on": date(2015, 1, 1) + timedelta(days=rng.randrange(0, 3650)),
                            "criticality": "A"
                            if mtype in ("CNC", "PRESS", "INJECTION_MOLDER", "OVEN")
                            else rng.choice(["B", "C"]),
                            "scope_path": mpath,
                        }
                    )
                    for stype, hz in SENSOR_SPECS:
                        sid = ids(spec["slug"], "sensor", f, li, pos, stype)
                        sensors.append(
                            {
                                "id": sid,
                                "organization_id": org_id,
                                "machine_id": mid,
                                "sensor_type": stype,
                                "ordinal": 1,
                                "unit": SENSOR_UNITS[stype],
                                "sample_hz": hz,
                                "scope_path": child_path(mpath, "s", sid),
                            }
                        )
                    if prev_mid is not None:
                        rels.append(
                            {
                                "id": ids(spec["slug"], "feeds", prev_mid, mid),
                                "organization_id": org_id,
                                "source_machine_id": prev_mid,
                                "target_machine_id": mid,
                                "relation": "FEEDS",
                            }
                        )
                    prev_mid = mid
        for model, rows in (
            (Factory, factories),
            (Department, departments),
            (ProductionLine, lines),
            (Machine, machines),
            (Sensor, sensors),
            (EquipmentRelationship, rels),
        ):
            _insert(conn, model, rows)
        counts["factories"] += len(factories)
        counts["departments"] += len(departments)
        counts["lines"] += len(lines)
        counts["machines"] += len(machines)
        counts["sensors"] += len(sensors)
        counts["relationships"] += len(rels)

        # ---- demo users (one per role) + a plant manager for each additional factory
        roles = list(DEMO_ROLES) + [
            ("plant_manager", f"factory:{f}", f"Plant Manager {f + 1}") for f in range(1, n_factories)
        ]
        users, assignments = [], []
        domain = spec["slug"].replace("-", "") + ".example"
        for role_key, scope, title in roles:
            handle = (
                role_key
                if not scope.startswith("factory:") or scope == "factory:0"
                else f"{role_key}{int(scope.split(':')[1]) + 1}"
            )
            uid = ids(spec["slug"], "user", handle)
            users.append(
                {
                    "id": uid,
                    "organization_id": org_id,
                    "entra_object_id": ids("oid", spec["slug"], handle),
                    "email": f"{handle.replace('_', '.')}@{domain}",
                    "display_name": title,
                }
            )
            if scope == "org":
                scope_type, scope_id, path = "ORG", org_id, opath
            elif scope.startswith("factory:"):
                fid = factory_ids[int(scope.split(":")[1])]
                scope_type, scope_id = "FACTORY", fid
                path = str(next(x["scope_path"] for x in factories if x["id"] == fid))
            else:
                fi, li = (int(x) for x in scope.split(":")[1].split("."))
                scope_type, scope_id = "LINE", line_ids[(fi, li)]
                path = str(next(x["scope_path"] for x in lines if x["id"] == scope_id))
            assignments.append(
                {
                    "id": ids(spec["slug"], "assign", handle),
                    "organization_id": org_id,
                    "user_id": uid,
                    "role_key": role_key,
                    "scope_type": scope_type,
                    "scope_id": scope_id,
                    "scope_path": path,
                }
            )
            result.demo_users.append(
                {
                    "org": spec["slug"],
                    "role": role_key,
                    "scope": f"{scope_type}",
                    "user_id": str(uid),
                    "oid": str(users[-1]["entra_object_id"]),
                    "email": users[-1]["email"],
                    "name": f"{title} ({spec['name']})",
                }
            )
        _insert(conn, User, users)
        _insert(conn, RoleAssignment, assignments)
        counts["users"] += len(users)
        counts["role_assignments"] += len(assignments)

        # ---- technicians: a small crew per factory; the demo technician user is the first of factory 0
        tech_user = next(u["id"] for u in users if str(u["email"]).startswith("maintenance.technician@"))
        technicians = []
        for f, factory in enumerate(factories):
            for t, (tname, skills, shift) in enumerate(TECHNICIANS):
                linked = f == 0 and t == 0
                technicians.append(
                    {
                        "id": ids(spec["slug"], "technician", f, t),
                        "organization_id": org_id,
                        "user_id": tech_user if linked else None,
                        "factory_id": factory["id"],
                        "name": "Maintenance Technician" if linked else f"{tname} ({factory['code']})",
                        "skills": skills,
                        "shift": shift,
                        "scope_path": factory["scope_path"],
                    }
                )
        _insert(conn, Technician, technicians)
        counts["technicians"] += len(technicians)

    counts["users"] += 1  # platform admin
    result.counts = counts
    return result


RESET_TABLES = (
    # Tables with no foreign key to organizations, which TRUNCATE ... CASCADE would not reach. Ids are
    # deterministic (machines, messages, readings by seq), so stale rows would swallow re-generated data.
    "bus_messages",
    "processed_messages",
    "ts_readings",
    "ts_minute",
    "api_idempotency",
    "audit_events",
    "equipment_relationships",
    "sensors",
    "machines",
    "machine_models",
    "production_lines",
    "departments",
    "factories",
    "role_assignments",
    "users",
    "user_identities",
    "organizations",
)


def reset_database(conn: Connection) -> None:
    """Remove all tenant data (owner connection; local/test environments only)."""
    conn.execute(text(f"TRUNCATE {', '.join(RESET_TABLES)} RESTART IDENTITY CASCADE"))


def write_demo_users(result: SeedResult, state_dir: Path) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "demo-users.json"
    path.write_text(json.dumps(result.demo_users, indent=2))
    return path
