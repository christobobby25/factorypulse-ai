"""Committed event JSON Schemas (repo ``schemas/``) must match the Pydantic models."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from factorypulse.events.models import MachineTelemetry
from factorypulse.events.schemas import DEFAULT_OUT, build, render
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import synthetic_fleet


def test_committed_schemas_match_models() -> None:
    expected = build()
    committed = {p.name for p in DEFAULT_OUT.glob("*.json")}
    assert committed == set(expected), "run `uv run fp-schemas export` and commit schemas/"
    stale = [name for name, schema in expected.items() if (DEFAULT_OUT / name).read_text() != render(schema)]
    assert stale == [], f"stale schemas {stale}: run `uv run fp-schemas export`"


def test_simulator_output_conforms_to_the_telemetry_contract() -> None:
    """Round-trip simulator messages through the validating model (the simulator builds them unvalidated)."""
    tick = next(
        iter(
            Simulator(
                synthetic_fleet(lines=1, machines_per_line=3), seed=1, start=datetime(2026, 1, 1, tzinfo=UTC)
            ).ticks(1)
        )
    )
    for msg in tick.messages:
        again = MachineTelemetry.model_validate(json.loads(msg.model_dump_json()))
        assert again == msg
