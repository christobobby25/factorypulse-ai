"""Stream processor and simulator behaviour (no I/O)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from factorypulse.events.models import AnomalyType, MachineRunState, Severity
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import MachineSpec, synthetic_fleet
from factorypulse.simulator.scenarios import Injection, Kind
from factorypulse.stream.processor import DetectedAnomaly, StreamProcessor

START = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def fleet() -> list[MachineSpec]:
    return synthetic_fleet(lines=2, machines_per_line=5, factories=1)


def _processor(fleet: list[MachineSpec]) -> StreamProcessor:
    return StreamProcessor({m.info.machine_id: m.info for m in fleet})


def _run(proc: StreamProcessor, sim: Simulator, duration_s: float) -> list[DetectedAnomaly]:
    out: list[DetectedAnomaly] = []
    for tick in sim.ticks(duration_s):
        for msg in tick.messages:
            out += proc.process(msg, tick.ts)
        out += proc.advance_watermark(tick.ts)
    return out


def test_simulator_is_deterministic(fleet: list[MachineSpec]) -> None:
    a = [m.model_dump() for t in Simulator(fleet, seed=1, start=START).ticks(30) for m in t.messages]
    b = [m.model_dump() for t in Simulator(fleet, seed=1, start=START).ticks(30) for m in t.messages]
    c = [m.model_dump() for t in Simulator(fleet, seed=2, start=START).ticks(30) for m in t.messages]
    assert a == b
    assert a != c
    assert len(a) == 30 * len(fleet)


def test_sequence_numbers_derive_from_event_time(fleet: list[MachineSpec]) -> None:
    """seq = epoch_ms // interval_ms, so re-sending the same period yields the same ids and seqs (replay-safe)."""
    tick = next(iter(Simulator(fleet, seed=1, start=START).ticks(1)))
    msg = tick.messages[0]
    assert msg.seq == int(START.timestamp() * 1000) // 1000
    again = next(iter(Simulator(fleet, seed=1, start=START).ticks(1))).messages[0]
    assert again.event_id == msg.event_id


def test_healthy_fleet_raises_nothing(fleet: list[MachineSpec]) -> None:
    proc = _processor(fleet)
    assert _run(proc, Simulator(fleet, seed=11, start=START), 1200) == []
    assert proc.stats.messages == 1200 * len(fleet)


def test_duplicates_and_replays_are_dropped(fleet: list[MachineSpec]) -> None:
    target = fleet[0].info.machine_id
    inj = [Injection(Kind.SUDDEN_FAILURE, 60, 60, [target])]
    proc = _processor(fleet)
    first = _run(proc, Simulator(fleet, seed=3, start=START, injections=inj), 180)
    assert [a.anomaly_type for a in first] == [AnomalyType.FAULT]
    replay = _run(proc, Simulator(fleet, seed=3, start=START, injections=inj), 180)
    assert replay == []
    assert proc.stats.duplicates == 180 * len(fleet)


def test_fault_is_immediate_and_ids_are_deterministic(fleet: list[MachineSpec]) -> None:
    target = fleet[2].info.machine_id
    inj = [Injection(Kind.SUDDEN_FAILURE, 120, 60, [target])]
    a = _run(_processor(fleet), Simulator(fleet, seed=5, start=START, injections=inj), 240)
    b = _run(_processor(fleet), Simulator(fleet, seed=5, start=START, injections=inj), 240)
    assert len(a) == 1
    fault = a[0]
    assert fault.machine.machine_id == target
    assert fault.severity is Severity.CRITICAL
    assert fault.window_start == START + timedelta(seconds=120)
    assert fault.evidence.get("error_code") == "E-DRIVE-OVERCURRENT"
    assert [x.anomaly_id for x in a] == [x.anomaly_id for x in b]
    assert [x.dedup_key for x in a] == [x.dedup_key for x in b]


def test_silence_raises_offline_once_and_rearms_after_recovery(fleet: list[MachineSpec]) -> None:
    proc = _processor(fleet)
    sim = Simulator(fleet[:1], seed=1, start=START)
    ticks = list(sim.ticks(120))
    out: list[DetectedAnomaly] = []
    for tick in ticks[:60]:
        for msg in tick.messages:
            out += proc.process(msg, tick.ts)
    silent_from = ticks[59].ts
    for s in range(1, 91):  # 90 s without data; the watermark keeps moving
        out += proc.advance_watermark(silent_from + timedelta(seconds=s))
    offline = [a for a in out if a.anomaly_type is AnomalyType.OFFLINE]
    assert len(offline) == 1
    assert offline[0].severity is Severity.HIGH
    assert offline[0].window_start == silent_from
    # It talks again; a second outage is a new episode.
    resumed = ticks[60].messages[0].model_copy(update={"seq": 10**12, "ts": silent_from + timedelta(seconds=91)})
    proc.process(resumed)
    later = [a for s in range(1, 40) for a in proc.advance_watermark(resumed.ts + timedelta(seconds=s))]
    assert [a.anomaly_type for a in later] == [AnomalyType.OFFLINE]
    assert later[0].anomaly_id != offline[0].anomaly_id


def test_stopped_machines_are_not_offline(fleet: list[MachineSpec]) -> None:
    proc = _processor(fleet)
    tick = next(iter(Simulator(fleet[:1], seed=1, start=START).ticks(1)))
    msg = tick.messages[0].model_copy(update={"state": MachineRunState.MAINTENANCE})
    proc.process(msg)
    assert proc.advance_watermark(msg.ts + timedelta(minutes=10)) == []


def test_watermark_can_be_scoped_to_a_partition(fleet: list[MachineSpec]) -> None:
    proc = _processor(fleet)
    tick = next(iter(Simulator(fleet[:2], seed=1, start=START).ticks(1)))
    for msg in tick.messages:
        proc.process(msg)
    a = tick.messages[0].machine_id
    out = proc.advance_watermark(tick.ts + timedelta(minutes=5), only={a})
    assert {x.machine.machine_id for x in out} == {a}


def test_unknown_and_foreign_machines_are_ignored(fleet: list[MachineSpec]) -> None:
    other = synthetic_fleet(lines=1, machines_per_line=1, factories=1, seed=99)
    proc = _processor(fleet)
    msg = next(iter(Simulator(other, seed=1, start=START).ticks(1))).messages[0]
    assert proc.process(msg) == []
    assert proc.stats.unknown_machine == 1
    # A machine id we know, claimed by a different organization, is not trusted either.
    known = next(iter(Simulator(fleet[:1], seed=1, start=START).ticks(1))).messages[0]
    assert proc.process(known.model_copy(update={"org_id": msg.org_id})) == []
    assert proc.stats.unknown_machine == 2


def test_health_reflects_active_anomalies(fleet: list[MachineSpec]) -> None:
    target = fleet[0].info.machine_id
    proc = _processor(fleet)
    _run(proc, Simulator(fleet, seed=3, start=START, injections=[Injection(Kind.SUDDEN_FAILURE, 30, 60, [target])]), 60)
    states = {s.machine_id: s for s in proc.take_dirty_states()}
    assert states[target].state == "FAULT"
    assert states[target].active_anomalies == 1
    assert states[target].health_score < min(s.health_score for mid, s in states.items() if mid != target)
    assert proc.take_dirty_states() == []


def test_a_lagging_gateway_does_not_fake_a_throughput_drop(fleet: list[MachineSpec]) -> None:
    """Two gateways share a partition; one delivers 8 s behind the other (beyond the 5 s grace), as at startup
    or after a reconnect. Its windows close on the leader's watermark before their last readings arrive. Those
    readings are late and dropped: they must not reopen a closed window, which would count the same 10 s twice and
    make the 5-minute throughput window look short of production (M10, found at fleet scale)."""
    lagging = {m.info.machine_id for m in fleet[: len(fleet) // 2]}
    proc = _processor(fleet)
    out: list[DetectedAnomaly] = []
    ticks = list(Simulator(fleet, seed=11, start=START).ticks(1200))
    for i, tick in enumerate(ticks):
        for msg in tick.messages:
            if msg.machine_id not in lagging:
                out += proc.process(msg, tick.ts)
        if i >= 8:
            delayed = ticks[i - 8]
            for msg in delayed.messages:
                if msg.machine_id in lagging:
                    out += proc.process(msg, tick.ts)
        out += proc.advance_watermark(tick.ts)
    assert [a.anomaly_type for a in out if a.anomaly_type is AnomalyType.THROUGHPUT_DROP] == []
    assert proc.stats.late > 0
