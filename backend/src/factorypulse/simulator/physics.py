"""Lightweight machine physics. Not a high-fidelity model, but coupled and plausible:

* load drives RPM, power and the temperature set-point;
* temperature follows its set-point with a first-order lag (τ = 120 s);
* vibration rises with bearing wear; power rises with wear (friction);
* machines take short IDLE micro-stops (waiting for parts), cooling and spinning down;
* every sensor has Gaussian noise, plus rare BAD-quality readings.

Fault scenarios act through the ``Perturbation`` fields; the physics turns them into symptoms.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from factorypulse.events.models import MachineRunState, ReadingQuality
from factorypulse.simulator.fleet import MachineSpec

TEMP_TAU_S = 120.0
HEATED_TYPES = {"OVEN", "INJECTION_MOLDER"}
NOISE = {"TEMPERATURE": 0.004, "VIBRATION": 0.03, "PRESSURE": 0.01, "RPM": 0.005, "POWER": 0.02}


@dataclass
class Perturbation:
    """Scenario effects active at a tick. Neutral values = healthy machine."""

    heat_offset: float = 0.0  # added to the temperature set-point (degC)
    wear: float = 0.0  # 0 = new bearings; 1 = vibration x2.6, power x1.5
    vibration_factor: float = 1.0
    fault_code: str | None = None  # forces FAULT
    offline: bool = False  # stops reporting entirely
    throughput_factor: float = 1.0


class MachineSim:
    def __init__(self, spec: MachineSpec, rng: np.random.Generator, start_ts: float) -> None:
        self.spec = spec
        self.rng = rng
        self.nominal = {k: env.nominal for k, env in spec.info.envelopes.items()}
        self.phase = float(rng.uniform(0, 2 * math.pi))
        self.load = 0.92
        self.temperature = self._temp_setpoint(self.load, 0.0)
        self.operating_hours = float(rng.uniform(2_000, 40_000))
        self.production_count = int(rng.integers(100_000, 2_000_000))
        self._production_frac = 0.0
        self.idle_remaining_s = 0.0
        self.state = MachineRunState.RUNNING

    def _temp_setpoint(self, load: float, heat_offset: float) -> float:
        base = self.nominal.get("TEMPERATURE", 50.0)
        return base * (0.92 + 0.08 * load) + heat_offset

    def step(
        self, ts: float, dt: float, p: Perturbation
    ) -> tuple[MachineRunState, dict[str, tuple[float, ReadingQuality]]]:
        rng = self.rng
        # ---- operating mode
        if p.fault_code:
            self.state = MachineRunState.FAULT
        elif self.idle_remaining_s > 0:
            self.idle_remaining_s -= dt
            self.state = MachineRunState.IDLE
        elif rng.random() < 0.0008 * dt:  # roughly one micro-stop per ~20 minutes
            self.idle_remaining_s = float(rng.uniform(15, 60))
            self.state = MachineRunState.IDLE
        else:
            self.state = MachineRunState.RUNNING

        running = self.state is MachineRunState.RUNNING
        target_load = 0.9 + 0.06 * math.sin(ts / 2820.0 + self.phase) + float(rng.normal(0, 0.01))
        self.load = target_load if running else 0.0

        # ---- thermal + mechanical state
        if running:
            setpoint = self._temp_setpoint(self.load, p.heat_offset)
        else:  # heated process equipment holds temperature while idle; mechanical machines cool down
            hold = 0.97 if self.spec.info.machine_type in HEATED_TYPES else 0.75
            setpoint = self.nominal.get("TEMPERATURE", 50.0) * hold + p.heat_offset
        self.temperature += (setpoint - self.temperature) * (1 - math.exp(-dt / TEMP_TAU_S))
        if running:
            self.operating_hours += dt / 3600
            rate = self.spec.info.target_units_per_hour / 3600 * dt * min(1.0, self.load / 0.9) * p.throughput_factor
            self._production_frac += rate
            whole = int(self._production_frac)
            self.production_count += whole
            self._production_frac -= whole

        nominal = self.nominal
        values: dict[str, float] = {}
        if "TEMPERATURE" in nominal:
            values["TEMPERATURE"] = self.temperature
        if "VIBRATION" in nominal:
            spin = (0.85 + 0.15 * self.load) if running else 0.08
            values["VIBRATION"] = nominal["VIBRATION"] * spin * (1 + 1.6 * p.wear) * p.vibration_factor
        if "PRESSURE" in nominal:
            values["PRESSURE"] = nominal["PRESSURE"] * ((0.96 + 0.04 * self.load) if running else 0.85)
        if "RPM" in nominal:
            values["RPM"] = nominal["RPM"] * self.load / 0.92 if running else 0.0
        if "POWER" in nominal:
            values["POWER"] = nominal["POWER"] * ((0.35 + 0.65 * self.load) * (1 + 0.5 * p.wear) if running else 0.12)

        readings: dict[str, tuple[float, ReadingQuality]] = {}
        for sensor, value in values.items():
            noisy = value + float(rng.normal(0, NOISE[sensor] * nominal[sensor]))
            if rng.random() < 0.0005:
                readings[sensor] = (0.0, ReadingQuality.BAD)
            else:
                readings[sensor] = (max(0.0, noisy), ReadingQuality.GOOD)
        return self.state, readings
