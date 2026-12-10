"""Static reference data for synthetic plants: machine models with operating envelopes, line layouts, names."""

from __future__ import annotations

from typing import Any


def _rng(unit: str, nominal: float, warn: float, crit: float, slope: float | None = None) -> dict[str, Any]:
    """Symmetric envelope helper: warn/crit are fractional deviations from nominal."""
    out: dict[str, Any] = {
        "unit": unit,
        "nominal": nominal,
        "min_warn": round(nominal * (1 - warn), 3),
        "max_warn": round(nominal * (1 + warn), 3),
        "min_crit": round(nominal * (1 - crit), 3),
        "max_crit": round(nominal * (1 + crit), 3),
    }
    if slope is not None:
        out["max_slope_per_min"] = slope
    return out


def _vib(nominal: float) -> dict[str, Any]:
    # Vibration has a floor of zero and only the upper bound matters (ISO 10816-style zones).
    return {
        "unit": "mm/s",
        "nominal": nominal,
        "min_warn": 0.0,
        "max_warn": round(nominal * 1.8, 3),
        "min_crit": 0.0,
        "max_crit": round(nominal * 2.8, 3),
    }


MACHINE_MODELS: list[dict[str, Any]] = [
    {
        "manufacturer": "Kestrel Machine Works",
        "model": "KMC-500 5-Axis",
        "machine_type": "CNC",
        "operating_profile": {
            "TEMPERATURE": _rng("degC", 62, 0.25, 0.45, 2.5),
            "VIBRATION": _vib(2.8),
            "PRESSURE": _rng("bar", 6.0, 0.15, 0.3),
            "RPM": _rng("rpm", 12000, 0.2, 0.35),
            "POWER": _rng("kW", 18.5, 0.3, 0.5),
        },
    },
    {
        "manufacturer": "Halvorsen Presses",
        "model": "HP-250 Servo",
        "machine_type": "PRESS",
        "operating_profile": {
            "TEMPERATURE": _rng("degC", 55, 0.25, 0.45, 2.0),
            "VIBRATION": _vib(4.5),
            "PRESSURE": _rng("bar", 210, 0.12, 0.25),
            "RPM": _rng("rpm", 60, 0.2, 0.4),
            "POWER": _rng("kW", 45, 0.3, 0.5),
        },
    },
    {
        "manufacturer": "Polymera",
        "model": "PX-180 Injection",
        "machine_type": "INJECTION_MOLDER",
        "operating_profile": {
            "TEMPERATURE": _rng("degC", 230, 0.08, 0.15, 4.0),
            "VIBRATION": _vib(2.2),
            "PRESSURE": _rng("bar", 1400, 0.1, 0.2),
            "RPM": _rng("rpm", 180, 0.2, 0.35),
            "POWER": _rng("kW", 32, 0.3, 0.5),
        },
    },
    {
        "manufacturer": "Linden Conveyance",
        "model": "LC-Modular Belt",
        "machine_type": "CONVEYOR",
        "operating_profile": {
            "TEMPERATURE": _rng("degC", 38, 0.3, 0.55, 1.5),
            "VIBRATION": _vib(1.8),
            "PRESSURE": _rng("bar", 4.0, 0.2, 0.4),
            "RPM": _rng("rpm", 1450, 0.15, 0.3),
            "POWER": _rng("kW", 4.0, 0.3, 0.55),
        },
    },
    {
        "manufacturer": "Arcturus Robotics",
        "model": "AR-6 Welding Arm",
        "machine_type": "ROBOT",
        "operating_profile": {
            "TEMPERATURE": _rng("degC", 48, 0.25, 0.45, 2.0),
            "VIBRATION": _vib(1.5),
            "PRESSURE": _rng("bar", 5.5, 0.15, 0.3),
            "RPM": _rng("rpm", 3000, 0.2, 0.35),
            "POWER": _rng("kW", 7.5, 0.3, 0.5),
        },
    },
    {
        "manufacturer": "Thermvale",
        "model": "TV-Cure 900",
        "machine_type": "OVEN",
        "operating_profile": {
            "TEMPERATURE": _rng("degC", 180, 0.06, 0.12, 3.0),
            "VIBRATION": _vib(0.8),
            "PRESSURE": _rng("bar", 1.2, 0.2, 0.4),
            "RPM": _rng("rpm", 900, 0.15, 0.3),
            "POWER": _rng("kW", 60, 0.2, 0.4),
        },
    },
    {
        "manufacturer": "Boxwell Automation",
        "model": "BW-Flow Packager",
        "machine_type": "PACKAGER",
        "operating_profile": {
            "TEMPERATURE": _rng("degC", 40, 0.3, 0.5, 1.5),
            "VIBRATION": _vib(2.0),
            "PRESSURE": _rng("bar", 6.0, 0.15, 0.3),
            "RPM": _rng("rpm", 1200, 0.2, 0.35),
            "POWER": _rng("kW", 5.5, 0.3, 0.5),
        },
    },
]

# Product families and the ordered machine types that make up a line producing them.
LINE_LAYOUTS: dict[str, list[str]] = {
    "Precision Shafts": [
        "CONVEYOR",
        "CNC",
        "CNC",
        "ROBOT",
        "CNC",
        "OVEN",
        "ROBOT",
        "CONVEYOR",
        "PACKAGER",
        "CONVEYOR",
    ],
    "Stamped Brackets": [
        "CONVEYOR",
        "PRESS",
        "PRESS",
        "ROBOT",
        "PRESS",
        "OVEN",
        "ROBOT",
        "CONVEYOR",
        "PACKAGER",
        "CONVEYOR",
    ],
    "Polymer Housings": [
        "CONVEYOR",
        "INJECTION_MOLDER",
        "INJECTION_MOLDER",
        "ROBOT",
        "OVEN",
        "ROBOT",
        "CNC",
        "CONVEYOR",
        "PACKAGER",
        "CONVEYOR",
    ],
}

SENSOR_SPECS: list[tuple[str, float]] = [
    ("TEMPERATURE", 1.0),
    ("VIBRATION", 10.0),
    ("PRESSURE", 1.0),
    ("RPM", 1.0),
    ("POWER", 1.0),
]

ORGS: list[dict[str, Any]] = [
    {
        "slug": "acme-precision",
        "name": "Acme Precision Manufacturing",
        "sites": [
            ("US", "America/Chicago", "Joliet"),
            ("US", "America/Detroit", "Lansing"),
            ("MX", "America/Monterrey", "Monterrey"),
            ("US", "America/New_York", "Albany"),
        ],
    },
    {
        "slug": "borealis-components",
        "name": "Borealis Components",
        "sites": [
            ("FI", "Europe/Helsinki", "Tampere"),
            ("DE", "Europe/Berlin", "Leipzig"),
            ("PL", "Europe/Warsaw", "Wroclaw"),
            ("SE", "Europe/Stockholm", "Vasteras"),
        ],
    },
    {
        "slug": "cobalt-industries",
        "name": "Cobalt Industries",
        "sites": [
            ("JP", "Asia/Tokyo", "Nagoya"),
            ("KR", "Asia/Seoul", "Ulsan"),
            ("IN", "Asia/Kolkata", "Pune"),
        ],
    },
]

DEPARTMENTS = [("MACH", "Machining & Forming"), ("ASSY", "Assembly & Finishing")]

# Demo users per organization: (role, scope) where scope is "org", "factory:<n>" or "line:<factory>.<line>".
DEMO_ROLES: list[tuple[str, str, str]] = [
    ("org_admin", "org", "Org Admin"),
    ("plant_manager", "factory:0", "Plant Manager"),
    ("production_manager", "factory:0", "Production Manager"),
    ("maintenance_manager", "factory:0", "Maintenance Manager"),
    ("maintenance_technician", "line:0.0", "Maintenance Technician"),
    ("quality_manager", "factory:0", "Quality Manager"),
    ("supply_chain_manager", "org", "Supply Chain Manager"),
    ("data_analyst", "org", "Data Analyst"),
    ("executive", "org", "Executive"),
    ("auditor", "org", "Auditor"),
    ("erp_integration", "org", "ERP Integration (service)"),
]


# (name, skills, shift) — one crew per factory
TECHNICIANS: list[tuple[str, list[str], str]] = [
    ("Technician A", ["mechanical", "hydraulics"], "DAY"),
    ("Technician B", ["electrical", "controls"], "DAY"),
    ("Technician C", ["mechanical", "thermal"], "SWING"),
]


# ---------------------------------------------------------------- operations domains (M5)

# (code, name, country, lead_time_days, on_time_rate, quality_rating) — one supply base per organization
SUPPLIERS: list[tuple[str, str, str, int, float, float]] = [
    ("SUP-001", "Northfield Steel Supply", "US", 7, 0.97, 4.5),
    ("SUP-002", "Rheinmetall Bar Stock", "DE", 14, 0.94, 4.4),
    ("SUP-003", "Polaris Polymers", "FI", 10, 0.96, 4.6),
    ("SUP-004", "Keystone Fasteners", "US", 5, 0.98, 4.2),
    ("SUP-005", "Meridian Bearings", "JP", 21, 0.92, 4.7),
    ("SUP-006", "Atlas Coatings", "MX", 9, 0.95, 4.0),
    ("SUP-007", "Vistula Packaging", "PL", 6, 0.97, 4.1),
    ("SUP-008", "Hanseong Electronics", "KR", 18, 0.93, 4.3),
]

# (sku, description, item_type, unit, unit_cost, daily_usage, supplier index, families that consume it)
MATERIALS: list[tuple[str, str, str, str, float, float, int, tuple[str, ...]]] = [
    ("RM-STL-4140", "4140 alloy steel bar, 40 mm", "RAW_MATERIAL", "kg", 2.80, 900.0, 0, ("Precision Shafts",)),
    ("RM-STL-1018", "1018 cold-rolled steel coil", "RAW_MATERIAL", "kg", 1.60, 1200.0, 1, ("Stamped Brackets",)),
    ("RM-PA66-GF30", "PA66 GF30 polymer resin", "RAW_MATERIAL", "kg", 4.20, 650.0, 2, ("Polymer Housings",)),
    ("CP-BRG-6204", "Deep-groove ball bearing 6204", "COMPONENT", "ea", 3.10, 400.0, 4, ("Precision Shafts",)),
    ("CP-FST-M8", "M8 flange bolt, zinc plated", "COMPONENT", "ea", 0.12, 3000.0, 3, ("Stamped Brackets",)),
    ("CP-PCB-CTRL", "Controller PCB assembly", "COMPONENT", "ea", 18.50, 150.0, 7, ("Polymer Housings",)),
    ("RM-PWD-BLK", "Black powder coat", "RAW_MATERIAL", "kg", 9.40, 60.0, 5, ("Stamped Brackets",)),
    ("PK-CTN-M", "Shipping carton, medium", "COMPONENT", "ea", 0.65, 800.0, 6, ()),
    ("SP-SPN-BRG", "Spindle bearing kit (spare)", "SPARE_PART", "ea", 420.00, 0.2, 4, ()),
]

# Finished goods per product family: (sku prefix, units per batch)
PRODUCTS: dict[str, tuple[str, int]] = {
    "Precision Shafts": ("FG-SHAFT", 600),
    "Stamped Brackets": ("FG-BRKT", 1500),
    "Polymer Housings": ("FG-HSG", 900),
}

# (code, category, severity, weight) — baseline defect mix (scenarios skew it)
DEFECT_CODES: list[tuple[str, str, str, int]] = [
    ("DIM-OD-OOT", "DIMENSIONAL", "MAJOR", 5),
    ("DIM-LEN", "DIMENSIONAL", "MINOR", 4),
    ("SRF-SCRATCH", "SURFACE", "MINOR", 6),
    ("SRF-PAINT-RUN", "SURFACE", "MINOR", 3),
    ("MAT-INCLUSION", "MATERIAL", "MAJOR", 2),
    ("MAT-SHORT-SHOT", "MATERIAL", "MAJOR", 2),
    ("ASM-MISSING-FST", "ASSEMBLY", "CRITICAL", 1),
    ("FUN-LEAK", "FUNCTIONAL", "CRITICAL", 1),
]
