"""Synthetic knowledge base (doc 06 §6): equipment troubleshooting guides and SOPs, seeded per organization.

All text is invented for the demo dataset. Documents are organization-wide (``scope_path`` = the org root); the
``search_knowledge`` tool also returns factory documents a caller can see.
"""

from __future__ import annotations

from typing import Any

# (key, doc_type, machine_type | None, title, content)
DOCS: list[tuple[str, str, str | None, str, str]] = [
    (
        "tg-cnc",
        "TROUBLESHOOTING",
        "CNC",
        "CNC machining centre: overheating and spindle vibration",
        "Spindle or enclosure temperature rising more than 5 degC per hour above the operating envelope usually "
        "means coolant starvation: check the coolant concentration and level, clean the chip conveyor filter and "
        "confirm the chiller fan runs. Rising vibration together with temperature points at spindle bearing wear; "
        "record a vibration spectrum and plan a bearing replacement within the week. Dimensional defects (DIM-OD-OOT) "
        "on parts from one machine often follow thermal growth: verify tool offsets after warm-up. Lock out the "
        "machine if the spindle temperature exceeds the envelope maximum for more than 15 minutes.",
    ),
    (
        "tg-press",
        "TROUBLESHOOTING",
        "PRESS",
        "Hydraulic press: pressure loss, vibration and overheating",
        "Hydraulic oil above 60 degC degrades seals; check the oil cooler, the return filter differential pressure "
        "and the oil level. Abnormal vibration at the ram usually comes from worn gibs or a loose die clamp; "
        "inspect at the next changeover. A falling pressure trend with constant RPM indicates internal pump leakage "
        "or a relief valve drifting open. Surface scratches (SRF-SCRATCH) on pressed parts can come from debris on "
        "the die; clean and inspect the die before blaming the material.",
    ),
    (
        "tg-imm",
        "TROUBLESHOOTING",
        "INJECTION_MOLDER",
        "Injection moulding machine: barrel temperature and short shots",
        "Short shots (MAT-SHORT-SHOT) appear when melt temperature is low, the resin is wet, or a material lot has "
        "a different melt flow index. When short shots cluster on one resin lot across several machines, the lot is "
        "the likely cause: quarantine it, request the supplier certificate of analysis and switch to another lot. "
        "When they cluster on one machine across lots, check heater bands and thermocouples. Inclusions "
        "(MAT-INCLUSION) point at contaminated regrind or a contaminated resin lot.",
    ),
    (
        "tg-conveyor",
        "TROUBLESHOOTING",
        "CONVEYOR",
        "Conveyors: throughput drops and motor overheating",
        "A throughput drop with normal motor current means starvation from upstream or blockage downstream; check "
        "the neighbouring stations before the conveyor. Motor temperature rising with current indicates belt "
        "tension or a seized roller. Vibration on a conveyor is usually a damaged roller bearing.",
    ),
    (
        "tg-robot",
        "TROUBLESHOOTING",
        "ROBOT",
        "Robot cells: faults, collisions and missing fasteners",
        "Repeated controller faults after a collision need a calibration check before restart. Missing fasteners "
        "(ASM-MISSING-FST) from a robot cell mean a feeder jam or a vacuum gripper leak; check the feeder sensor log. "
        "Joint temperature drift is normal under heavy cycles but sustained values above the envelope indicate gearbox "
        "lubrication problems.",
    ),
    (
        "tg-oven",
        "TROUBLESHOOTING",
        "OVEN",
        "Curing ovens: temperature uniformity and paint defects",
        "Paint runs (SRF-PAINT-RUN) increase when the oven ramps too slowly or the zone temperature is low. Check "
        "zone thermocouples against a calibrated probe and the burner flame. A rising exhaust temperature with stable "
        "zones indicates a failing recirculation fan.",
    ),
    (
        "tg-packager",
        "TROUBLESHOOTING",
        "PACKAGER",
        "Packaging machines: jams and leaks",
        "Seal leaks (FUN-LEAK) on packaged goods come from low sealing-jaw temperature or contaminated film; check "
        "the film lot and the jaw temperature. Jams are mostly film tension problems.",
    ),
    (
        "sop-defect-spike",
        "SOP",
        None,
        "SOP Q-12: responding to a defect spike",
        "1. Confirm the spike with the inspection data of the last shift. 2. Build a Pareto by defect code, machine "
        "and material lot. 3. If one material lot accounts for more than half of the defect units, quarantine the "
        "lot and inform the supplier quality engineer; switch the line to another lot. 4. If one machine accounts "
        "for most units, request a maintenance inspection of that machine. 5. Increase the inspection frequency "
        "(tightened sampling) until three consecutive inspections pass.",
    ),
    (
        "sop-supplier-lot",
        "SOP",
        None,
        "SOP Q-15: supplier lot non-conformance",
        "When a material lot is linked to defects: hold all remaining stock of the lot, open a supplier "
        "non-conformance report citing the defect counts, and request a replacement lot. Repeated non-conformance "
        "from one supplier within 90 days triggers a supplier review and qualification of an alternative source.",
    ),
    (
        "sop-stockout",
        "SOP",
        None,
        "SOP S-03: stock-out risk response",
        "For an item below safety stock with less than five days of cover: 1. confirm open purchase orders and their "
        "promised dates; 2. if the preferred supplier is delayed or disrupted, request quotes from approved "
        "alternative suppliers with the shortest lead time; 3. raise a purchase request for at least the shortfall "
        "until the next reliable delivery plus safety stock; 4. if no supply can arrive in time, ask production "
        "planning to resequence orders that consume the item.",
    ),
    (
        "sop-supplier-disruption",
        "SOP",
        None,
        "SOP S-07: supplier disruption",
        "A supplier marked DISRUPTED or INACTIVE is not a reliable source: do not count its open orders as incoming "
        "stock. Re-source critical items from alternative suppliers in good standing (status ACTIVE, on-time rate "
        "above 90 %). Purchase quantities stay within three months of typical usage.",
    ),
    (
        "sop-schedule",
        "SOP",
        None,
        "SOP P-04: rescheduling production orders",
        "Orders may be moved later when material or capacity is missing, preferably within their due date. Moving "
        "an order past its due date or to another line needs plant manager approval. Prefer moving lower-priority "
        "orders (priority 4-5) first.",
    ),
]


def rows(org_id: Any, opath: str, ids: Any, slug: str) -> list[dict[str, Any]]:
    return [
        {
            "id": ids(slug, "kb", key),
            "organization_id": org_id,
            "scope_path": opath,
            "doc_type": doc_type,
            "machine_type": machine_type,
            "title": title,
            "content": content,
            "source": f"seed:{key}",
        }
        for key, doc_type, machine_type, title, content in DOCS
    ]
