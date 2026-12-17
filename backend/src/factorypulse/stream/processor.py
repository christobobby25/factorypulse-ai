"""Per-machine windowing, duplicate suppression and anomaly detection (docs 04 §2.2 and §5).

Pure logic: no I/O. The Event Hubs runner (``stream.runner``) feeds messages in and persists the outputs;
the evaluation harness feeds simulator output in directly.

Design choices:

* **Event time.** Tumbling windows (default 10 s) per machine, keyed on the device timestamp. The partition
  key is the machine id, so each machine's messages arrive in order from one partition.
* **Duplicates.** ``seq`` is monotonic per machine; anything at or below the high-water mark is dropped.
* **Episodes, not alerts per window.** A detector raises once when a condition starts and again only if it
  escalates (e.g. MEDIUM → HIGH). The episode re-arms after N consecutive normal windows. This is the first
  stage of the escalation funnel: thousands of readings become a handful of anomalies.
* **Deterministic identities.** ``dedup_key`` is derived from machine, detector, sensor, episode start and
  severity, and the anomaly id is a UUIDv5 of it. Replaying the same telemetry yields the same ids, which the
  database then ignores.
"""

from __future__ import annotations

import math
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from factorypulse.events.models import AnomalyType, MachineRunState, MachineTelemetry, ReadingQuality, Severity

ANOMALY_NS = uuid.UUID("2b5f3c1a-8e1d-5a43-9f0e-6c7d8e9fa0b1")
SEVERITY_PENALTY = {Severity.LOW: 5, Severity.MEDIUM: 15, Severity.HIGH: 35, Severity.CRITICAL: 70}


@dataclass(frozen=True)
class Envelope:
    nominal: float
    min_warn: float
    max_warn: float
    min_crit: float
    max_crit: float
    max_slope_per_min: float | None = None

    @classmethod
    def from_profile(cls, raw: dict[str, Any]) -> Envelope:
        return cls(
            nominal=float(raw["nominal"]),
            min_warn=float(raw["min_warn"]),
            max_warn=float(raw["max_warn"]),
            min_crit=float(raw["min_crit"]),
            max_crit=float(raw["max_crit"]),
            max_slope_per_min=float(raw["max_slope_per_min"]) if raw.get("max_slope_per_min") else None,
        )


@dataclass(frozen=True)
class MachineInfo:
    machine_id: uuid.UUID
    org_id: uuid.UUID
    factory_id: uuid.UUID
    line_id: uuid.UUID
    machine_type: str
    envelopes: dict[str, Envelope]
    target_units_per_hour: int
    scope_path: str = ""
    last_seq: int | None = None


@dataclass(frozen=True)
class DetectorConfig:
    window_s: int = 10
    episode_clear_windows: int = 3
    slope_windows: int = 6  # temperature slope fitted over the last 60 s of window means
    zscore_threshold: float = 4.0
    zscore_consecutive: int = 3
    baseline_alpha: float = 0.02
    warmup_windows: int = 30  # 5 minutes of healthy operation before statistical detectors arm
    drift_alpha: float = 0.05
    drift_ratio: float = 0.15
    drift_sensors: tuple[str, ...] = ("VIBRATION", "POWER")
    zscore_sensors: tuple[str, ...] = ("VIBRATION",)
    silence_s: int = 30
    throughput_windows: int = 30  # 5 minutes
    throughput_ratio: float = 0.6
    late_window_grace_s: int = 5


@dataclass
class DetectedAnomaly:
    anomaly_id: uuid.UUID
    machine: MachineInfo
    detector: str
    anomaly_type: AnomalyType
    severity: Severity
    sensor_type: str | None
    window_start: datetime
    window_end: datetime
    evidence: dict[str, Any]
    dedup_key: str
    source_enqueued_at: datetime | None
    # W3C traceparent of the reading that completed the detection; the anomaly's span continues that trace.
    traceparent: str | None = None


@dataclass
class StateSnapshot:
    machine_id: uuid.UUID
    org_id: uuid.UUID
    state: str
    last_readings: dict[str, float]
    health_score: float
    active_anomalies: int
    operating_hours: float
    production_count: int
    last_error_code: str | None
    last_seq: int
    observed_at: datetime


@dataclass
class _Episode:
    start: float
    severity: Severity
    normal_streak: int = 0


@dataclass
class _Window:
    start: float
    sums: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    maxes: dict[str, float] = field(default_factory=dict)
    all_running: bool = True
    production_first: int | None = None
    production_last: int | None = None
    enqueued_at: datetime | None = None

    def add(self, sensor: str, value: float) -> None:
        self.sums[sensor] = self.sums.get(sensor, 0.0) + value
        self.counts[sensor] = self.counts.get(sensor, 0) + 1
        self.maxes[sensor] = max(self.maxes.get(sensor, value), value)

    def means(self) -> dict[str, float]:
        return {s: self.sums[s] / self.counts[s] for s in self.sums}


@dataclass
class _Baseline:
    mean: float = 0.0
    var: float = 0.0
    n: int = 0

    def update(self, x: float, alpha: float) -> None:
        if self.n == 0:
            self.mean, self.var = x, 0.0
        else:
            a = max(alpha, 1.0 / (self.n + 1))  # plain average during warm-up, EWMA afterwards
            delta = x - self.mean
            self.mean += a * delta
            self.var = (1 - a) * (self.var + a * delta * delta)
        self.n += 1


@dataclass
class _Tracker:
    info: MachineInfo
    last_seq: int = -1
    last_seen: float | None = None
    last_state: MachineRunState | None = None
    last_error: str | None = None
    last_readings: dict[str, float] = field(default_factory=dict)
    operating_hours: float = 0.0
    production_count: int = 0
    window: _Window | None = None
    temp_history: deque[tuple[float, float]] = field(default_factory=lambda: deque(maxlen=12))
    baselines: dict[str, _Baseline] = field(default_factory=dict)
    drift_ref: dict[str, float] = field(default_factory=dict)
    drift_fast: dict[str, float] = field(default_factory=dict)
    healthy_windows: int = 0
    z_streak: dict[str, int] = field(default_factory=dict)
    throughput: deque[tuple[int, bool]] = field(default_factory=lambda: deque(maxlen=60))
    last_window_count: int | None = None
    # End of the last closed window. A reading for a window that already closed (its gateway lags the partition's
    # watermark by more than the grace) is late: reopening the window would count those seconds twice (M10).
    closed_until: float | None = None
    episodes: dict[tuple[str, str | None], _Episode] = field(default_factory=dict)
    dirty: bool = False


@dataclass
class ProcessorStats:
    messages: int = 0
    duplicates: int = 0
    unknown_machine: int = 0
    late: int = 0
    windows: int = 0
    anomalies: int = 0


def _ts(dt: datetime) -> float:
    return dt.timestamp()


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


class StreamProcessor:
    def __init__(self, machines: dict[uuid.UUID, MachineInfo], config: DetectorConfig | None = None) -> None:
        self.config = config or DetectorConfig()
        self.trackers: dict[uuid.UUID, _Tracker] = {}
        self.stats = ProcessorStats()
        self.watermark: float | None = None
        self.update_registry(machines)

    # ------------------------------------------------------------------ registry

    def update_registry(self, machines: dict[uuid.UUID, MachineInfo]) -> None:
        for mid, info in machines.items():
            tracker = self.trackers.get(mid)
            if tracker is None:
                self.trackers[mid] = _Tracker(info=info, last_seq=info.last_seq if info.last_seq is not None else -1)
            else:
                tracker.info = info

    # ------------------------------------------------------------------ ingestion

    def process(self, msg: MachineTelemetry, enqueued_at: datetime | None = None) -> list[DetectedAnomaly]:
        self.stats.messages += 1
        tracker = self.trackers.get(msg.machine_id)
        if tracker is None or tracker.info.org_id != msg.org_id:
            self.stats.unknown_machine += 1
            return []
        if msg.seq <= tracker.last_seq:
            self.stats.duplicates += 1
            return []
        tracker.last_seq = msg.seq
        ts = _ts(msg.ts)
        self.watermark = ts if self.watermark is None else max(self.watermark, ts)
        out: list[DetectedAnomaly] = []

        # The machine is talking again: close any OFFLINE episode.
        tracker.episodes.pop(("silence", None), None)
        out += self._state_transition(tracker, msg, ts, enqueued_at)

        tracker.last_seen = ts
        tracker.last_state = msg.state
        tracker.last_error = msg.error_code
        tracker.operating_hours = msg.operating_hours
        tracker.production_count = msg.production_count
        tracker.dirty = True

        w = self.config.window_s
        window_start = math.floor(ts / w) * w
        if tracker.closed_until is not None and window_start < tracker.closed_until:
            self.stats.late += 1
            return out
        if tracker.window is None:
            tracker.window = _Window(start=window_start)
        elif window_start > tracker.window.start:
            out += self._close_window(tracker)
            tracker.window = _Window(start=window_start)
        elif window_start < tracker.window.start:
            self.stats.late += 1
            return out
        win = tracker.window
        win.enqueued_at = enqueued_at
        if msg.state is not MachineRunState.RUNNING:
            win.all_running = False
        if win.production_first is None:
            win.production_first = msg.production_count
        win.production_last = msg.production_count
        for reading in msg.readings:
            if reading.quality is ReadingQuality.BAD:
                continue
            win.add(reading.type, reading.value)
            tracker.last_readings[reading.type] = reading.value
        return out

    def advance_watermark(self, watermark: datetime, only: set[uuid.UUID] | None = None) -> list[DetectedAnomaly]:
        """Close windows of machines that went quiet and raise OFFLINE for RUNNING machines that stopped
        reporting. Call periodically with the max event time seen (or wall-clock time in real-time mode).
        ``only`` restricts the check to machines whose events share that watermark (one Event Hubs partition)."""
        wm = _ts(watermark)
        self.watermark = wm if self.watermark is None else max(self.watermark, wm)
        out: list[DetectedAnomaly] = []
        trackers = self.trackers.values() if only is None else (self.trackers[m] for m in only if m in self.trackers)
        for tracker in trackers:
            if tracker.last_seen is None:
                continue
            win = tracker.window
            if win and wm >= win.start + self.config.window_s + self.config.late_window_grace_s:
                out += self._close_window(tracker)
                tracker.window = None
            silent_for = wm - tracker.last_seen
            if (
                silent_for >= self.config.silence_s
                and tracker.last_state in (MachineRunState.RUNNING, MachineRunState.IDLE)
                and ("silence", None) not in tracker.episodes
            ):
                tracker.episodes[("silence", None)] = _Episode(start=tracker.last_seen, severity=Severity.HIGH)
                tracker.dirty = True
                out.append(
                    self._anomaly(
                        tracker,
                        "silence",
                        AnomalyType.OFFLINE,
                        Severity.HIGH,
                        None,
                        tracker.last_seen,
                        wm,
                        {"silent_seconds": round(silent_for, 1)},
                        tracker.last_seen,
                        None,
                    )
                )
        return out

    # ------------------------------------------------------------------ detectors

    def _state_transition(
        self, tracker: _Tracker, msg: MachineTelemetry, ts: float, enqueued_at: datetime | None
    ) -> list[DetectedAnomaly]:
        key = ("state_fault", None)
        faulted = msg.state is MachineRunState.FAULT
        if faulted and key not in tracker.episodes:
            tracker.episodes[key] = _Episode(start=ts, severity=Severity.CRITICAL)
            return [
                self._anomaly(
                    tracker,
                    "state_fault",
                    AnomalyType.FAULT,
                    Severity.CRITICAL,
                    None,
                    ts,
                    ts,
                    {
                        "state": msg.state.value,
                        "error_code": msg.error_code,
                        "previous_state": tracker.last_state.value if tracker.last_state else None,
                    },
                    ts,
                    enqueued_at,
                )
            ]
        if not faulted and msg.state is MachineRunState.RUNNING:
            tracker.episodes.pop(key, None)
        return []

    def _close_window(self, tracker: _Tracker) -> list[DetectedAnomaly]:
        win = tracker.window
        if win is None:
            return []
        self.stats.windows += 1
        cfg = self.config
        end = win.start + cfg.window_s
        tracker.closed_until = end if tracker.closed_until is None else max(tracker.closed_until, end)
        means = win.means()
        triggered: dict[tuple[str, str | None], tuple[AnomalyType, Severity, dict[str, Any]]] = {}
        if win.production_last is not None:
            # Delta from the previous window's last count, so units completed between windows are not lost.
            baseline = tracker.last_window_count if tracker.last_window_count is not None else win.production_first
            if baseline is not None:
                tracker.throughput.append((max(0, win.production_last - baseline), win.all_running))
            tracker.last_window_count = win.production_last

        if win.all_running and means:
            info = tracker.info
            # 1. static envelope thresholds
            for sensor, value in means.items():
                env = info.envelopes.get(sensor)
                if env is None:
                    continue
                severity = None
                if value > env.max_crit or value < env.min_crit:
                    severity = Severity.HIGH
                elif value > env.max_warn or value < env.min_warn:
                    severity = Severity.MEDIUM
                if severity:
                    above = value > env.nominal
                    kind = (
                        AnomalyType.OVERHEATING
                        if sensor == "TEMPERATURE" and above
                        else AnomalyType.ABNORMAL_VIBRATION
                        if sensor == "VIBRATION" and above
                        else AnomalyType.OUT_OF_RANGE
                    )
                    threshold = (
                        (env.max_crit if severity is Severity.HIGH else env.max_warn)
                        if above
                        else (env.min_crit if severity is Severity.HIGH else env.min_warn)
                    )
                    triggered[("threshold", sensor)] = (
                        kind,
                        severity,
                        {
                            "sensor_type": sensor,
                            "observed": round(value, 3),
                            "threshold": threshold,
                            "nominal": env.nominal,
                        },
                    )

            # 2. temperature rate of change
            if "TEMPERATURE" in means:
                tracker.temp_history.append((end, means["TEMPERATURE"]))
                env = info.envelopes.get("TEMPERATURE")
                pts = list(tracker.temp_history)[-cfg.slope_windows :]
                if (
                    env
                    and env.max_slope_per_min
                    and len(pts) == cfg.slope_windows
                    and pts[-1][0] - pts[0][0] <= cfg.window_s * (cfg.slope_windows + 1)
                ):
                    slope = _slope_per_min(pts)
                    # Rising fast *above* normal. Recovering to normal after an idle period is not overheating.
                    if slope > env.max_slope_per_min and means["TEMPERATURE"] > env.nominal:
                        triggered[("temp_rate_of_change", "TEMPERATURE")] = (
                            AnomalyType.OVERHEATING,
                            Severity.HIGH,
                            {
                                "sensor_type": "TEMPERATURE",
                                "slope_per_min": round(slope, 3),
                                "threshold": env.max_slope_per_min,
                                "observed": round(means["TEMPERATURE"], 3),
                            },
                        )

            # 3. statistical detectors against the machine's own learned baseline
            healthy = not triggered
            for sensor in cfg.zscore_sensors:
                if sensor not in means:
                    continue
                base = tracker.baselines.setdefault(sensor, _Baseline())
                x = means[sensor]
                if base.n >= cfg.warmup_windows:
                    floor = 0.02 * abs(info.envelopes[sensor].nominal) if sensor in info.envelopes else 1e-6
                    sd = max(math.sqrt(base.var), floor)
                    z = (x - base.mean) / sd
                    if z > cfg.zscore_threshold:
                        tracker.z_streak[sensor] = tracker.z_streak.get(sensor, 0) + 1
                        healthy = False
                    else:
                        tracker.z_streak[sensor] = 0
                    if tracker.z_streak[sensor] >= cfg.zscore_consecutive:
                        triggered[("zscore", sensor)] = (
                            AnomalyType.ABNORMAL_VIBRATION,
                            Severity.HIGH,
                            {
                                "sensor_type": sensor,
                                "observed": round(x, 3),
                                "baseline": round(base.mean, 3),
                                "zscore": round(z, 2),
                                "threshold": cfg.zscore_threshold,
                            },
                        )
                if tracker.z_streak.get(sensor, 0) == 0 and not triggered:
                    base.update(x, cfg.baseline_alpha)  # learn only from normal windows

            if healthy:
                tracker.healthy_windows += 1
            for sensor in cfg.drift_sensors:
                if sensor not in means:
                    continue
                x = means[sensor]
                if sensor not in tracker.drift_ref:
                    if tracker.healthy_windows >= cfg.warmup_windows and sensor in tracker.baselines:
                        tracker.drift_ref[sensor] = tracker.baselines[sensor].mean
                    elif tracker.healthy_windows >= cfg.warmup_windows:
                        tracker.drift_ref[sensor] = x
                    tracker.drift_fast[sensor] = x
                    continue
                fast = tracker.drift_fast[sensor] = (1 - cfg.drift_alpha) * tracker.drift_fast[
                    sensor
                ] + cfg.drift_alpha * x
                ref = tracker.drift_ref[sensor]
                if ref and (fast - ref) / abs(ref) > cfg.drift_ratio:
                    triggered[("ewma_drift", sensor)] = (
                        AnomalyType.DEGRADATION,
                        Severity.MEDIUM,
                        {
                            "sensor_type": sensor,
                            "observed": round(fast, 3),
                            "baseline": round(ref, 3),
                            "drift_ratio": round((fast - ref) / abs(ref), 3),
                            "threshold": cfg.drift_ratio,
                        },
                    )

            # 4. throughput vs. line target
            recent = list(tracker.throughput)[-cfg.throughput_windows :]
            if len(recent) == cfg.throughput_windows and all(running for _, running in recent):
                expected = info.target_units_per_hour * cfg.throughput_windows * cfg.window_s / 3600
                produced = sum(d for d, _ in recent)
                if expected > 0 and produced < cfg.throughput_ratio * expected:
                    triggered[("throughput_drop", None)] = (
                        AnomalyType.THROUGHPUT_DROP,
                        Severity.MEDIUM,
                        {"observed": produced, "expected": round(expected, 1), "threshold": cfg.throughput_ratio},
                    )

        evaluated = win.all_running and bool(means)
        return self._settle_episodes(tracker, triggered, win.start, end, win.enqueued_at, evaluated)

    def _settle_episodes(
        self,
        tracker: _Tracker,
        triggered: dict[tuple[str, str | None], tuple[AnomalyType, Severity, dict[str, Any]]],
        start: float,
        end: float,
        enqueued_at: datetime | None,
        evaluated: bool = True,
    ) -> list[DetectedAnomaly]:
        out: list[DetectedAnomaly] = []
        if not evaluated:
            # Idle/stopped windows say nothing about a condition: they neither confirm nor clear episodes.
            return out
        for key, (kind, severity, evidence) in triggered.items():
            episode = tracker.episodes.get(key)
            if episode is None:
                tracker.episodes[key] = _Episode(start=start, severity=severity)
                out.append(
                    self._anomaly(tracker, key[0], kind, severity, key[1], start, end, evidence, start, enqueued_at)
                )
            else:
                episode.normal_streak = 0
                if severity.rank > episode.severity.rank:  # escalation within the same episode
                    episode.severity = severity
                    out.append(
                        self._anomaly(
                            tracker, key[0], kind, severity, key[1], start, end, evidence, episode.start, enqueued_at
                        )
                    )
        for key in [k for k in tracker.episodes if k not in triggered and k[0] not in ("state_fault", "silence")]:
            episode = tracker.episodes[key]
            episode.normal_streak += 1
            if episode.normal_streak >= self.config.episode_clear_windows:
                del tracker.episodes[key]
        return out

    def _anomaly(
        self,
        tracker: _Tracker,
        detector: str,
        kind: AnomalyType,
        severity: Severity,
        sensor: str | None,
        start: float,
        end: float,
        evidence: dict[str, Any],
        episode_start: float,
        enqueued_at: datetime | None,
    ) -> DetectedAnomaly:
        info = tracker.info
        dedup_key = f"{info.machine_id}:{detector}:{sensor or '-'}:{_dt(episode_start).isoformat()}:{severity.value}"
        self.stats.anomalies += 1
        return DetectedAnomaly(
            anomaly_id=uuid.uuid5(ANOMALY_NS, f"{info.org_id}:{dedup_key}"),
            machine=info,
            detector=detector,
            anomaly_type=kind,
            severity=severity,
            sensor_type=sensor,
            window_start=_dt(start),
            window_end=_dt(end),
            evidence=evidence,
            dedup_key=dedup_key,
            source_enqueued_at=enqueued_at,
        )

    # ------------------------------------------------------------------ state output

    def take_dirty_states(self) -> list[StateSnapshot]:
        out = []
        for tracker in self.trackers.values():
            if not tracker.dirty or tracker.last_seen is None or tracker.last_state is None:
                continue
            tracker.dirty = False
            penalty = sum(SEVERITY_PENALTY[e.severity] for e in tracker.episodes.values())
            offline = ("silence", None) in tracker.episodes
            out.append(
                StateSnapshot(
                    machine_id=tracker.info.machine_id,
                    org_id=tracker.info.org_id,
                    state=MachineRunState.OFFLINE.value if offline else tracker.last_state.value,
                    last_readings={k: round(v, 3) for k, v in tracker.last_readings.items()},
                    health_score=float(max(0, 100 - penalty)),
                    active_anomalies=len(tracker.episodes),
                    operating_hours=tracker.operating_hours,
                    production_count=tracker.production_count,
                    last_error_code=tracker.last_error,
                    last_seq=tracker.last_seq,
                    observed_at=_dt(tracker.last_seen),
                )
            )
        return out


def _slope_per_min(points: list[tuple[float, float]]) -> float:
    n = len(points)
    mean_t = sum(t for t, _ in points) / n
    mean_v = sum(v for _, v in points) / n
    num = sum((t - mean_t) * (v - mean_v) for t, v in points)
    den = sum((t - mean_t) ** 2 for t, _ in points)
    return 0.0 if den == 0 else num / den * 60.0
