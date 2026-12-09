"""Detection-quality gate: every injected fault is found, with (almost) no false alarms, on several seeds.

The simulator and detectors were designed together, so these numbers are a regression baseline for the
synthetic world, not a claim about real plants (see docs/validation/M2.md).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from factorypulse.simulator.evaluate import run_evaluation
from factorypulse.simulator.fleet import MachineSpec, synthetic_fleet
from factorypulse.simulator.scenarios import preset

START = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)

# (preset, simulated seconds, max detection delay in seconds per fault kind)
CASES = [
    ("healthy", 1800, {}),
    ("overheating", 1200, {"overheating": 120}),
    ("abnormal_vibration", 1200, {"abnormal_vibration": 40}),
    ("sudden_failure", 1200, {"sudden_failure": 1}),
    ("factory_downtime", 1500, {"factory_downtime": 45}),
    ("gradual_degradation", 2700, {"gradual_degradation": 1500}),
]


@pytest.fixture(scope="module")
def fleet() -> list[MachineSpec]:
    return synthetic_fleet()


@pytest.mark.parametrize("seed", [3, 8])
@pytest.mark.parametrize(("scenario", "duration", "max_delay"), CASES, ids=[c[0] for c in CASES])
def test_detection_gate(
    fleet: list[MachineSpec], scenario: str, duration: int, max_delay: dict[str, float], seed: int
) -> None:
    result = run_evaluation(fleet, preset(scenario, fleet, seed), seed=seed, start=START, duration_s=duration)
    assert result.recall == 1.0, [m.kind for m in result.missed]
    assert result.false_positives == [], [(f.detector, f.machine.machine_type) for f in result.false_positives]
    for kind, limit in max_delay.items():
        assert max(result.delays_s[kind]) <= limit, result.delays_s


def test_mixed_scenario_funnel(fleet: list[MachineSpec]) -> None:
    """A busy hour: several faults on 40 machines collapse ~720k readings into a handful of anomalies."""
    result = run_evaluation(fleet, preset("mixed", fleet, 5), seed=5, start=START, duration_s=3600)
    assert result.recall == 1.0
    assert result.precision >= 0.95
    assert result.readings / max(1, result.anomalies) > 10_000
