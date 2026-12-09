"""The simulated fleet: which machines exist, their sensors and operating envelopes.

Loaded from the database (the seeded asset hierarchy), or built synthetically for DB-free evaluation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, text

from factorypulse.seed.catalog import LINE_LAYOUTS, MACHINE_MODELS, SENSOR_SPECS
from factorypulse.stream.processor import Envelope, MachineInfo

UNITS = {"TEMPERATURE": "degC", "VIBRATION": "mm/s", "PRESSURE": "bar", "RPM": "rpm", "POWER": "kW"}


@dataclass(frozen=True)
class MachineSpec:
    info: MachineInfo
    asset_tag: str
    factory_code: str
    sensors: dict[str, uuid.UUID]  # sensor type -> sensor id


def load_fleet(
    conn: Connection,
    *,
    org_slug: str | None = None,
    factory_code: str | None = None,
    line_limit: int | None = None,
) -> list[MachineSpec]:
    """Read the fleet with the owner connection (simulator = trusted device-side tooling, local/dev only)."""
    rows = conn.execute(
        text("""
            SELECT m.id, m.organization_id, d.factory_id, m.line_id, mm.machine_type, mm.operating_profile,
                   l.target_units_per_hour, m.scope_path::text, m.asset_tag, f.code AS factory_code,
                   dense_rank() OVER (ORDER BY f.code, l.code) AS line_rank,
                   (SELECT jsonb_object_agg(s.sensor_type, s.id) FROM sensors s
                     WHERE s.machine_id = m.id AND s.archived_at IS NULL) AS sensors
            FROM machines m
            JOIN production_lines l ON l.id = m.line_id
            JOIN departments d ON d.id = l.department_id
            JOIN factories f ON f.id = d.factory_id
            JOIN organizations o ON o.id = m.organization_id
            JOIN machine_models mm ON mm.id = m.machine_model_id
            WHERE m.archived_at IS NULL
              AND (CAST(:org AS text) IS NULL OR o.slug = :org)
              AND (CAST(:factory AS text) IS NULL OR f.code = :factory)
            ORDER BY f.code, l.code, m.line_position
        """),
        {"org": org_slug, "factory": factory_code},
    ).all()
    fleet = []
    for r in rows:
        if line_limit is not None and r.line_rank > line_limit:
            continue
        fleet.append(
            MachineSpec(
                info=_info(
                    r.id,
                    r.organization_id,
                    r.factory_id,
                    r.line_id,
                    r.machine_type,
                    r.operating_profile,
                    r.target_units_per_hour,
                    r.scope_path,
                ),
                asset_tag=r.asset_tag,
                factory_code=r.factory_code,
                sensors={k: uuid.UUID(v) for k, v in (r.sensors or {}).items()},
            )
        )
    return fleet


def _info(
    mid: uuid.UUID,
    org: uuid.UUID,
    factory: uuid.UUID,
    line: uuid.UUID,
    mtype: str,
    profile: dict[str, Any],
    target: int,
    path: str = "",
) -> MachineInfo:
    return MachineInfo(
        machine_id=mid,
        org_id=org,
        factory_id=factory,
        line_id=line,
        machine_type=mtype,
        envelopes={k: Envelope.from_profile(v) for k, v in profile.items()},
        target_units_per_hour=target,
        scope_path=path,
    )


def synthetic_fleet(
    lines: int = 4, machines_per_line: int = 10, factories: int = 2, seed: int = 7
) -> list[MachineSpec]:
    """A DB-free fleet with the same machine models and line layouts as the seed generator."""
    ns = uuid.UUID(int=seed)
    org = uuid.uuid5(ns, "org")
    models = {m["machine_type"]: m["operating_profile"] for m in MACHINE_MODELS}
    families = list(LINE_LAYOUTS)
    fleet = []
    for li in range(lines):
        f = li % factories
        factory = uuid.uuid5(ns, f"factory{f}")
        line = uuid.uuid5(ns, f"line{li}")
        layout = LINE_LAYOUTS[families[li % len(families)]]
        for pos in range(machines_per_line):
            mtype = layout[pos % len(layout)]
            mid = uuid.uuid5(ns, f"machine{li}.{pos}")
            fleet.append(
                MachineSpec(
                    info=_info(mid, org, factory, line, mtype, models[mtype], 180),
                    asset_tag=f"F{f}-{li + 1:02d}-{pos + 1:02d}",
                    factory_code=f"F{f}",
                    sensors={stype: uuid.uuid5(mid, stype) for stype, _ in SENSOR_SPECS},
                )
            )
    return fleet
