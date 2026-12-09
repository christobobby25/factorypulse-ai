"""Deterministic telemetry generation.

Every ``(fleet, seed, start, interval, injections)`` yields byte-identical telemetry. Each machine has its own
random stream derived from ``(seed, machine id)``, so adding or removing machines never changes another
machine's series. ``seq`` is the tick index since the Unix epoch, so replays of the same period carry the same
sequence numbers and are recognised as duplicates downstream.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np

from factorypulse.events.models import MachineRunState, MachineTelemetry, Reading
from factorypulse.simulator.fleet import UNITS, MachineSpec
from factorypulse.simulator.physics import MachineSim, Perturbation
from factorypulse.simulator.scenarios import Injection

EVENT_NS = uuid.UUID("9d1e0c3b-7a2f-5e64-8b1c-4f5e6d7c8b9a")


@dataclass(frozen=True)
class Tick:
    ts: datetime
    messages: list[MachineTelemetry]


class Simulator:
    def __init__(
        self,
        fleet: list[MachineSpec],
        *,
        seed: int,
        start: datetime,
        interval_s: float = 1.0,
        injections: list[Injection] | None = None,
    ) -> None:
        if start.tzinfo is None:
            raise ValueError("start must be timezone-aware")
        self.fleet = fleet
        self.seed = seed
        self.start = start.astimezone(UTC)
        self.interval_s = interval_s
        self.injections = injections or []
        start_ts = self.start.timestamp()
        self.sims = [
            MachineSim(
                spec, np.random.default_rng(np.random.SeedSequence([seed, *_words(spec.info.machine_id)])), start_ts
            )
            for spec in fleet
        ]

    def ticks(self, duration_s: float) -> Iterator[Tick]:
        n = int(duration_s / self.interval_s)
        interval_ms = round(self.interval_s * 1000)
        for i in range(n):
            t = i * self.interval_s
            ts = self.start + timedelta(seconds=t)
            epoch_ms = round(ts.timestamp() * 1000)
            seq = epoch_ms // interval_ms
            messages = []
            for sim in self.sims:
                spec = sim.spec
                p = Perturbation()
                for inj in self.injections:
                    inj.apply(spec, t, p)
                state, readings = sim.step(ts.timestamp(), self.interval_s, p)
                if p.offline:
                    continue
                info = spec.info
                messages.append(
                    MachineTelemetry.model_construct(
                        event_id=uuid.uuid5(EVENT_NS, f"{info.machine_id}:{seq}"),
                        org_id=info.org_id,
                        factory_id=info.factory_id,
                        line_id=info.line_id,
                        machine_id=info.machine_id,
                        seq=seq,
                        ts=ts,
                        state=state,
                        operating_hours=round(sim.operating_hours, 4),
                        production_count=sim.production_count,
                        error_code=p.fault_code if state is MachineRunState.FAULT else None,
                        readings=[
                            Reading.model_construct(
                                sensor_id=spec.sensors[s],
                                type=s,  # type: ignore[arg-type]  # keys come from the sensor catalog
                                value=round(v, 4),
                                unit=UNITS[s],
                                quality=q,
                            )
                            for s, (v, q) in readings.items()
                            if s in spec.sensors
                        ],
                    )
                )
            yield Tick(ts=ts, messages=messages)


def _words(u: uuid.UUID) -> list[int]:
    return [(u.int >> (32 * k)) & 0xFFFFFFFF for k in range(4)]
