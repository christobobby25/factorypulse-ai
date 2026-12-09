"""Detector evaluation against simulator ground truth (precision, recall, detection delay).

Runs the simulator in fast (non-real-time) mode and feeds the stream processor directly, with no I/O. The same
detector code runs in production via ``stream.runner``.

Scoring:

* **Recall:** a labelled fault counts as detected if at least one anomaly of an *expected* type is raised on
  that machine between onset and end + grace.
* **Precision:** an anomaly is a true positive if it falls on a labelled machine between onset and end + grace
  (any type: a seized drive legitimately also shows out-of-range power). Anything else is a false positive.
* **Detection delay:** first expected-type detection time (window end) minus onset.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import MachineSpec
from factorypulse.simulator.scenarios import GroundTruth, Injection, ground_truth
from factorypulse.stream.processor import DetectedAnomaly, DetectorConfig, StreamProcessor

GRACE = timedelta(minutes=2)


@dataclass
class EvalResult:
    labels: int
    detected: int
    anomalies: int
    true_positives: int
    false_positives: list[DetectedAnomaly] = field(default_factory=list)
    missed: list[GroundTruth] = field(default_factory=list)
    delays_s: dict[str, list[float]] = field(default_factory=dict)
    messages: int = 0
    readings: int = 0

    @property
    def precision(self) -> float:
        return self.true_positives / self.anomalies if self.anomalies else 1.0

    @property
    def recall(self) -> float:
        return self.detected / self.labels if self.labels else 1.0

    def summary(self) -> dict[str, Any]:
        return {
            "labels": self.labels,
            "detected": self.detected,
            "recall": round(self.recall, 3),
            "anomalies": self.anomalies,
            "false_positives": len(self.false_positives),
            "precision": round(self.precision, 3),
            "messages": self.messages,
            "readings": self.readings,
            "funnel_ratio": round(self.readings / max(1, self.anomalies)),
            "delay_s": {
                k: {"median": round(statistics.median(v), 1), "max": round(max(v), 1)}
                for k, v in sorted(self.delays_s.items())
            },
        }


def run_evaluation(
    fleet: list[MachineSpec],
    injections: list[Injection],
    *,
    seed: int,
    start: datetime,
    duration_s: float,
    config: DetectorConfig | None = None,
) -> EvalResult:
    sim = Simulator(fleet, seed=seed, start=start, injections=injections)
    processor = StreamProcessor({m.info.machine_id: m.info for m in fleet}, config)
    anomalies: list[DetectedAnomaly] = []
    messages = readings = 0
    for tick in sim.ticks(duration_s):
        for msg in tick.messages:
            messages += 1
            readings += len(msg.readings)
            anomalies += processor.process(msg)
        anomalies += processor.advance_watermark(tick.ts)
    # A fault that starts inside the last minute (or after the run) cannot be judged; leave it out.
    horizon = start + timedelta(seconds=duration_s - 60)
    labels = [g for g in ground_truth(injections, start) if g.onset < horizon]
    return score(anomalies, labels, messages, readings)


def score(
    anomalies: list[DetectedAnomaly], labels: list[GroundTruth], messages: int = 0, readings: int = 0
) -> EvalResult:
    by_machine: dict[Any, list[GroundTruth]] = {}
    for label in labels:
        by_machine.setdefault(label.machine_id, []).append(label)

    def covering(a: DetectedAnomaly) -> GroundTruth | None:
        for label in by_machine.get(a.machine.machine_id, []):
            if label.onset - timedelta(seconds=10) <= a.window_end and a.window_start <= label.end + GRACE:
                return label
        return None

    tp = 0
    fps = []
    for a in anomalies:
        if covering(a):
            tp += 1
        else:
            fps.append(a)
    detected, missed = 0, []
    delays: dict[str, list[float]] = {}
    for label in labels:
        hits = [
            a
            for a in anomalies
            if a.machine.machine_id == label.machine_id
            and a.anomaly_type.value in label.expected_types
            and label.onset - timedelta(seconds=10) <= a.window_end <= label.end + GRACE
        ]
        if hits:
            detected += 1
            first = min(a.window_end for a in hits)
            delays.setdefault(label.kind, []).append(max(0.0, (first - label.onset).total_seconds()))
        else:
            missed.append(label)
    return EvalResult(
        labels=len(labels),
        detected=detected,
        anomalies=len(anomalies),
        true_positives=tp,
        false_positives=fps,
        missed=missed,
        delays_s=delays,
        messages=messages,
        readings=readings,
    )
