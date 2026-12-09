"""Fault scenarios: timed, composable perturbations with ground-truth labels.

A scenario file (YAML) or a built-in preset lists injections. Each injection targets machines and produces
a ``GroundTruth`` label: kind, machine, onset and end, and the anomaly types a correct detector should raise.
Labels never appear in telemetry; they go to a separate manifest used only for evaluation.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

import numpy as np

from factorypulse.events.models import AnomalyType
from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.physics import Perturbation


class Kind(StrEnum):
    OVERHEATING = "overheating"
    GRADUAL_DEGRADATION = "gradual_degradation"
    ABNORMAL_VIBRATION = "abnormal_vibration"
    SUDDEN_FAILURE = "sudden_failure"
    FACTORY_DOWNTIME = "factory_downtime"


EXPECTED: dict[Kind, set[AnomalyType]] = {
    Kind.OVERHEATING: {AnomalyType.OVERHEATING},
    Kind.GRADUAL_DEGRADATION: {AnomalyType.DEGRADATION, AnomalyType.ABNORMAL_VIBRATION},
    Kind.ABNORMAL_VIBRATION: {AnomalyType.ABNORMAL_VIBRATION},
    Kind.SUDDEN_FAILURE: {AnomalyType.FAULT},
    Kind.FACTORY_DOWNTIME: {AnomalyType.OFFLINE},
}

# Minimum onset so statistical detectors have finished their 5-minute warm-up.
MIN_ONSET_S = 420


@dataclass
class Injection:
    kind: Kind
    onset_s: float
    duration_s: float
    machine_ids: list[uuid.UUID]
    params: dict[str, Any] = field(default_factory=dict)

    def active(self, t: float) -> bool:
        return self.onset_s <= t < self.onset_s + self.duration_s

    def apply(self, spec: MachineSpec, t: float, p: Perturbation) -> None:
        """Mutate ``p`` with this injection's effect on ``spec`` at ``t`` seconds after the run start."""
        if spec.info.machine_id not in self.machine_ids or not self.active(t):
            return
        elapsed = t - self.onset_s
        if self.kind is Kind.OVERHEATING:
            env = spec.info.envelopes["TEMPERATURE"]
            peak = self.params.get("peak_offset", (env.max_crit - env.nominal) * 1.4)
            ramp = self.params.get("ramp_s", 180.0)
            p.heat_offset += peak * min(1.0, elapsed / ramp)
        elif self.kind is Kind.GRADUAL_DEGRADATION:
            p.wear += self.params.get("max_wear", 0.6) * min(1.0, elapsed / self.duration_s)
        elif self.kind is Kind.ABNORMAL_VIBRATION:
            p.vibration_factor *= self.params.get("factor", 3.0)
        elif self.kind is Kind.SUDDEN_FAILURE:
            p.fault_code = self.params.get("error_code", "E-DRIVE-OVERCURRENT")
        elif self.kind is Kind.FACTORY_DOWNTIME:
            p.offline = True


@dataclass(frozen=True)
class GroundTruth:
    kind: str
    machine_id: uuid.UUID
    onset: datetime
    end: datetime
    expected_types: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "machine_id": str(self.machine_id),
            "onset": self.onset.isoformat(),
            "end": self.end.isoformat(),
            "expected_types": list(self.expected_types),
        }


def _pick(
    fleet: list[MachineSpec], rng: np.random.Generator, used: set[uuid.UUID], want: str | None = None
) -> MachineSpec:
    candidates = [m for m in fleet if m.info.machine_id not in used and (want is None or want in m.info.envelopes)]
    choice = candidates[int(rng.integers(0, len(candidates)))]
    used.add(choice.info.machine_id)
    return choice


def preset(name: str, fleet: list[MachineSpec], seed: int) -> list[Injection]:
    """Built-in scenarios. Targets are chosen deterministically from the seed."""
    rng = np.random.default_rng(seed + 1000)
    used: set[uuid.UUID] = set()

    def one(kind: Kind, onset: float, duration: float, **params: Any) -> Injection:
        sensor = {
            Kind.OVERHEATING: "TEMPERATURE",
            Kind.ABNORMAL_VIBRATION: "VIBRATION",
            Kind.GRADUAL_DEGRADATION: "VIBRATION",
        }.get(kind)
        return Injection(kind, onset, duration, [_pick(fleet, rng, used, sensor).info.machine_id], params)

    def factory_down(onset: float, duration: float) -> Injection:
        factory = fleet[int(rng.integers(0, len(fleet)))].info.factory_id
        ids = [m.info.machine_id for m in fleet if m.info.factory_id == factory and m.info.machine_id not in used]
        used.update(ids)
        return Injection(Kind.FACTORY_DOWNTIME, onset, duration, ids)

    presets: dict[str, Callable[[], list[Injection]]] = {
        "healthy": lambda: [],
        "overheating": lambda: [one(Kind.OVERHEATING, 600, 900)],
        "gradual_degradation": lambda: [one(Kind.GRADUAL_DEGRADATION, 600, 5400)],
        "abnormal_vibration": lambda: [one(Kind.ABNORMAL_VIBRATION, 600, 300)],
        "sudden_failure": lambda: [one(Kind.SUDDEN_FAILURE, 600, 600)],
        "factory_downtime": lambda: [factory_down(900, 300)],
        "mixed": lambda: [
            one(Kind.OVERHEATING, 600, 900),
            one(Kind.GRADUAL_DEGRADATION, 480, 5400),
            one(Kind.ABNORMAL_VIBRATION, 1500, 300),
            one(Kind.SUDDEN_FAILURE, 2100, 600),
            one(Kind.OVERHEATING, 3000, 600),
            one(Kind.SUDDEN_FAILURE, 4200, 300),
        ],
    }
    if name not in presets:
        raise ValueError(f"unknown preset {name!r}; choose from {', '.join(sorted(presets))}")
    return presets[name]()


def from_spec(raw: list[dict[str, Any]], fleet: list[MachineSpec]) -> list[Injection]:
    """Injections from a scenario file. Targets: ``asset_tag``, ``asset_tags`` or ``factory_code``."""
    by_tag = {m.asset_tag: m for m in fleet}
    out = []
    for item in raw:
        if "factory_code" in item:
            ids = [m.info.machine_id for m in fleet if m.factory_code == item["factory_code"]]
        else:
            tags = item.get("asset_tags") or [item["asset_tag"]]
            missing = [t for t in tags if t not in by_tag]
            if missing:
                raise ValueError(f"unknown asset tags {missing}")
            ids = [by_tag[t].info.machine_id for t in tags]
        if not ids:
            raise ValueError(f"injection targets no machines: {item}")
        out.append(
            Injection(
                Kind(item["kind"]), float(item["onset_s"]), float(item["duration_s"]), ids, dict(item.get("params", {}))
            )
        )
    return out


def ground_truth(injections: list[Injection], start: datetime) -> list[GroundTruth]:
    from datetime import timedelta

    labels = []
    for inj in injections:
        for mid in inj.machine_ids:
            labels.append(
                GroundTruth(
                    kind=inj.kind.value,
                    machine_id=mid,
                    onset=start + timedelta(seconds=inj.onset_s),
                    end=start + timedelta(seconds=inj.onset_s + inj.duration_s),
                    expected_types=tuple(sorted(t.value for t in EXPECTED[inj.kind])),
                )
            )
    return labels
