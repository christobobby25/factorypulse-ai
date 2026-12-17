"""Benchmark helpers (M10): percentiles, the consumer harness's event batching and the detection scorer."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from factorypulse.bench.consumers import _events
from factorypulse.bench.ingest import load_labels
from factorypulse.bench.queries import percentile
from factorypulse.events.models import MachineRunState, MachineTelemetry
from factorypulse.stream.runner import _parse


def test_percentile_is_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 95
    assert percentile(values, 99) == 99
    assert percentile(values, 100) == 100
    assert percentile([7.0], 95) == 7
    assert percentile([3.0, 1.0, 2.0], 50) == 2


@pytest.mark.parametrize("per_event", [1, 4, 10])
def test_harness_events_are_the_gateway_format(per_event: int) -> None:
    messages = [
        MachineTelemetry(
            event_id=uuid.uuid4(),
            org_id=uuid.UUID(int=1),
            factory_id=uuid.UUID(int=2),
            line_id=uuid.UUID(int=3),
            machine_id=uuid.UUID(int=10 + i),
            seq=i,
            ts=datetime(2026, 1, 1, tzinfo=UTC),
            state=MachineRunState.RUNNING,
            operating_hours=1.0,
            production_count=i,
            readings=[],
        )
        for i in range(9)
    ]
    events = _events(messages, per_event)
    assert len(events) == -(-9 // per_event)
    if per_event > 1:
        assert isinstance(json.loads(events[0].body_as_str()), list)
    assert [m for m, _, _ in _parse(events, {"invalid": 0})] == messages


def test_labels_after_the_run_end_are_not_scored(tmp_path: Path) -> None:
    start = datetime(2026, 1, 1, 12, tzinfo=UTC)

    def label(onset_s: int) -> dict[str, object]:
        return {"kind": "overheating", "onset": (start + timedelta(seconds=onset_s)).isoformat()}

    short = tmp_path / "short.json"
    short.write_text(json.dumps({"start": start.isoformat(), "duration_s": 2400, "labels": [label(600), label(3000)]}))
    legacy = tmp_path / "legacy.json"  # written before manifests recorded the run length: every label counts
    legacy.write_text(json.dumps({"start": start.isoformat(), "labels": [label(4200)]}))

    labels, starts, not_due = load_labels([short, legacy])
    assert [lb["onset"] for lb in labels] == [label(600)["onset"], label(4200)["onset"]]
    assert starts == [start, start]
    assert not_due == 1
