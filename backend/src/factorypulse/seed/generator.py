"""Deterministic synthetic tenant generator.

The same ``(profile, seed)`` always produces identical ids and rows (UUIDv5 keyed by seed + natural key), so
tests, demos and the M2 telemetry simulator can rely on stable identifiers.
"""

from __future__ import annotations

import json
import random
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, insert, text

from factorypulse.authz.engine import child_path, org_path
from factorypulse.db.models import (
    BatchMaterialLot,
    Defect,
    Department,
    EquipmentRelationship,
    Factory,
    InventoryItem,
    KnowledgeDocument,
    Machine,
    MachineModel,
    MaterialLot,
    Organization,
    ProductionBatch,
    ProductionLine,
    ProductionOrder,
    PurchaseOrder,
    PurchaseOrderLine,
    QualityInspection,
    RoleAssignment,
    Sensor,
    Supplier,
    Technician,
    User,
)
from factorypulse.seed import knowledge
from factorypulse.seed.catalog import (
    DEFECT_CODES,
    DEMO_ROLES,
    DEPARTMENTS,
    LINE_LAYOUTS,
    MACHINE_MODELS,
    MATERIALS,
    ORGS,
    PRODUCTS,
    SENSOR_SPECS,
    SUPPLIERS,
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


def seed_database(conn: Connection, profile: Profile, seed: int = 42, now: datetime | None = None) -> SeedResult:
    """Insert one complete synthetic dataset. Caller owns the transaction. Runs as the schema owner, setting
    tenant context per organization so it also works where the owner is subject to FORCE RLS.

    Ids and quantities depend only on ``(profile, seed)``. Operational timestamps (orders, batches, purchase
    orders) are placed around ``now`` (default: the current hour) so the data is current when seeded."""
    now = (now or datetime.now(UTC)).replace(minute=0, second=0, microsecond=0)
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
            *OPERATIONS_COUNTS,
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
                        "inventory_adjustment_value_limit": 5000,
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

        line_factory = {lid: factory_ids[f] for (f, _), lid in line_ids.items()}
        quality_user = ids(spec["slug"], "user", "quality_manager")
        ops = _seed_operations(
            conn,
            ids,
            rng,
            slug=spec["slug"],
            org_id=org_id,
            opath=opath,
            factories=factories,
            lines=lines,
            line_factory=line_factory,
            machines=machines,
            quality_user=quality_user,
            now=now,
        )
        for k, v in ops.items():
            counts[k] += v
        docs = knowledge.rows(org_id, opath, ids, spec["slug"])
        _insert(conn, KnowledgeDocument, docs)
        counts["knowledge_documents"] += len(docs)

    counts["users"] += 1  # platform admin
    result.counts = counts
    return result


OPERATIONS_COUNTS = (
    "suppliers",
    "inventory_items",
    "material_lots",
    "purchase_orders",
    "production_orders",
    "production_batches",
    "quality_inspections",
    "defects",
    "knowledge_documents",
)


def _seed_operations(
    conn: Connection,
    ids: _Ids,
    rng: random.Random,
    *,
    slug: str,
    org_id: uuid.UUID,
    opath: str,
    factories: list[dict[str, Any]],
    lines: list[dict[str, Any]],
    line_factory: dict[uuid.UUID, uuid.UUID],
    machines: list[dict[str, Any]],
    quality_user: uuid.UUID,
    now: datetime,
) -> dict[str, int]:
    """Supply base, stock, purchase orders, production orders, batches and inspections for one organization.

    The baseline is healthy: every item has more than the at-risk horizon of cover, open purchase orders are on
    time, and inspections pass with a low defect rate. Scenarios (M5 simulator) push one of these off balance."""
    today = now.date()
    suppliers = [
        {
            "id": ids(slug, "supplier", code),
            "organization_id": org_id,
            "code": code,
            "name": name,
            "country": country,
            "status": "ACTIVE",
            "lead_time_days": lead,
            "on_time_delivery_rate": otd,
            "quality_rating": rating,
            "scope_path": opath,
        }
        for code, name, country, lead, otd, rating in SUPPLIERS
    ]
    items: list[dict[str, Any]] = []
    lots: list[dict[str, Any]] = []
    pos: list[dict[str, Any]] = []
    po_lines: list[dict[str, Any]] = []
    first_lot: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    po_n = 0
    for factory in factories:
        fid, fpath, fcode = factory["id"], factory["scope_path"], factory["code"]
        for m, (sku, desc, item_type, unit, cost, usage, sup, _families) in enumerate(MATERIALS):
            item_id = ids(slug, "item", fid, sku)
            supplier = suppliers[sup]
            items.append(
                {
                    "id": item_id,
                    "organization_id": org_id,
                    "factory_id": fid,
                    "sku": sku,
                    "description": desc,
                    "item_type": item_type,
                    "unit": unit,
                    "unit_cost": cost,
                    "quantity_on_hand": round(max(4.0, usage * rng.uniform(22, 35)), 0),
                    "quantity_reserved": 0,
                    "reorder_point": round(usage * 10, 3),
                    "safety_stock": round(usage * 4, 3),
                    "daily_usage": usage,
                    "preferred_supplier_id": supplier["id"],
                    "scope_path": fpath,
                }
            )
            for n in range(2):
                lot_id = ids(slug, "lot", fid, sku, n)
                first_lot.setdefault((fid, sku), lot_id)
                lots.append(
                    {
                        "id": lot_id,
                        "organization_id": org_id,
                        "inventory_item_id": item_id,
                        "supplier_id": supplier["id"],
                        "lot_number": f"{fcode}-{sku}-{today:%y}{m:02d}{n + 1}",
                        "received_at": now - timedelta(days=25 - 12 * n),
                        "quantity_received": round(max(2.0, usage * 20), 0),
                        "scope_path": fpath,
                    }
                )
            # One received purchase order in the past and, for consumed materials, one open order on the way.
            history = [("RECEIVED", today - timedelta(days=12 + m))]
            if item_type != "SPARE_PART":
                history.append(("SENT", today + timedelta(days=3 + (m % 6))))
            for status, expected in history:
                po_n += 1
                po_id = ids(slug, "po", po_n)
                qty = round(max(2.0, usage * 14), 0)
                pos.append(
                    {
                        "id": po_id,
                        "organization_id": org_id,
                        "po_number": f"PO-{po_n:06d}",
                        "supplier_id": supplier["id"],
                        "factory_id": fid,
                        "status": status,
                        "total_amount": round(qty * cost, 2),
                        "expected_delivery": expected,
                        "promised_delivery": expected,
                        "scope_path": fpath,
                    }
                )
                po_lines.append(
                    {
                        "id": ids(slug, "po-line", po_n),
                        "organization_id": org_id,
                        "purchase_order_id": po_id,
                        "inventory_item_id": item_id,
                        "quantity": qty,
                        "unit_price": cost,
                        "quantity_received": qty if status == "RECEIVED" else 0,
                        "scope_path": fpath,
                    }
                )

    orders: list[dict[str, Any]] = []
    batches: list[dict[str, Any]] = []
    uses: list[dict[str, Any]] = []
    inspections: list[dict[str, Any]] = []
    defects: list[dict[str, Any]] = []
    line_machines: dict[uuid.UUID, list[uuid.UUID]] = {}
    for mrow in machines:
        line_machines.setdefault(mrow["line_id"], []).append(mrow["id"])
    weights = [w for *_, w in DEFECT_CODES]
    mo_n = 0
    # (status, start offset h, duration h, due offset h, finished batches, running batch)
    plan = [
        ("COMPLETED", -40, 16, -12, 3, False),
        ("IN_PROGRESS", -7, 16, 24, 2, True),
        ("RELEASED", 9, 16, 48, 0, False),
        ("PLANNED", 25, 16, 72, 0, False),
    ]
    for line in lines:
        lid, lpath, family = line["id"], line["scope_path"], line["product_family"]
        fid = line_factory[lid]
        prefix, per_batch = PRODUCTS[family]
        materials = [mt for mt in MATERIALS if family in mt[7]] + [mt for mt in MATERIALS if mt[0] == "PK-CTN-M"]
        for status, start_h, dur_h, due_h, finished, running in plan:
            mo_n += 1
            order_id = ids(slug, "mo", mo_n)
            start = now + timedelta(hours=start_h)
            n_batches = finished + int(running)
            produced_total = 0
            for b in range(n_batches):
                b_start = start + timedelta(hours=b * 3)
                done = b < finished
                b_end = b_start + timedelta(hours=3) if done else None
                produced = int(per_batch * rng.uniform(0.92, 1.0)) if done else 0
                scrapped = rng.randint(0, 6) if done else 0
                produced_total += produced
                batch_id = ids(slug, "batch", mo_n, b)
                batches.append(
                    {
                        "id": batch_id,
                        "organization_id": org_id,
                        "production_order_id": order_id,
                        "line_id": lid,
                        "batch_number": f"MO-{mo_n:06d}-B{b + 1:02d}",
                        "started_at": b_start,
                        "ended_at": b_end,
                        "units_produced": produced,
                        "units_scrapped": scrapped,
                        "scope_path": lpath,
                    }
                )
                batch_lots = []
                for mt in materials:
                    lot_id = first_lot[(fid, mt[0])]
                    batch_lots.append(lot_id)
                    uses.append(
                        {
                            "organization_id": org_id,
                            "batch_id": batch_id,
                            "lot_id": lot_id,
                            "quantity": round(per_batch * (0.5 if mt[3] == "kg" else 1.0), 3),
                        }
                    )
                if b_end is None:
                    continue
                insp_id = ids(slug, "inspection", mo_n, b)
                bad = rng.choices([0, 1, 2], weights=[6, 3, 1])[0]
                inspections.append(
                    {
                        "id": insp_id,
                        "organization_id": org_id,
                        "batch_id": batch_id,
                        "line_id": lid,
                        "inspector_user_id": quality_user,
                        "inspection_type": "FINAL",
                        "sample_size": 80,
                        "defective_units": bad,
                        "result": "PASS",
                        "inspected_at": b_end + timedelta(minutes=20),
                        "scope_path": lpath,
                    }
                )
                for d in range(bad):
                    code, category, severity, _ = rng.choices(DEFECT_CODES, weights=weights)[0]
                    defects.append(
                        {
                            "id": ids(slug, "defect", mo_n, b, d),
                            "organization_id": org_id,
                            "inspection_id": insp_id,
                            "line_id": lid,
                            "machine_id": rng.choice(line_machines[lid]),
                            "lot_id": batch_lots[0],
                            "defect_code": code,
                            "category": category,
                            "severity": severity,
                            "quantity": 1,
                            "detected_at": b_end + timedelta(minutes=20),
                            "scope_path": lpath,
                        }
                    )
            orders.append(
                {
                    "id": order_id,
                    "organization_id": org_id,
                    "order_number": f"MO-{mo_n:06d}",
                    "line_id": lid,
                    "sku": f"{prefix}-{(mo_n % 7) + 1:02d}",
                    "quantity_planned": per_batch * 5 if status != "COMPLETED" else per_batch * finished,
                    "quantity_completed": produced_total,
                    "planned_start": start,
                    "planned_end": start + timedelta(hours=dur_h),
                    "due_at": now + timedelta(hours=due_h) if due_h > 0 else start + timedelta(hours=dur_h + 12),
                    "status": status,
                    "priority": 3,
                    "scope_path": lpath,
                }
            )

    for model, rows in (
        (Supplier, suppliers),
        (InventoryItem, items),
        (MaterialLot, lots),
        (PurchaseOrder, pos),
        (PurchaseOrderLine, po_lines),
        (ProductionOrder, orders),
        (ProductionBatch, batches),
        (BatchMaterialLot, uses),
        (QualityInspection, inspections),
        (Defect, defects),
    ):
        _insert(conn, model, rows)
    conn.execute(
        text("""INSERT INTO org_counters (organization_id, name, value)
                VALUES (:org, 'purchase_order', :po), (:org, 'production_order', :mo)"""),
        {"org": org_id, "po": po_n, "mo": mo_n},
    )
    return {
        "suppliers": len(suppliers),
        "inventory_items": len(items),
        "material_lots": len(lots),
        "purchase_orders": len(pos),
        "production_orders": len(orders),
        "production_batches": len(batches),
        "quality_inspections": len(inspections),
        "defects": len(defects),
    }


RESET_TABLES = (
    # Tables with no foreign key to organizations, which TRUNCATE ... CASCADE would not reach. Ids are
    # deterministic (machines, messages, readings by seq), so stale rows would swallow re-generated data.
    "bus_messages",
    "processed_messages",
    "ts_readings",
    "ts_minute",
    "ts_ingest_minute",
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
