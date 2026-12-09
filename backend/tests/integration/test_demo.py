"""``fp-demo incident``: the first-demo entry point must raise a fresh HIGH incident every time it is run, and refuse
(rather than report a stale incident) when its back-dated window would collide with telemetry already processed."""

from __future__ import annotations

from typing import Any

import pytest

from factorypulse import demo
from factorypulse.core.config import Settings
from factorypulse.simulator.scenarios import Kind
from tests.agent_support import clean, owner_exec
from tests.streaming_support import seeded_fleet

pytestmark = pytest.mark.db
ORG = "acme-precision"


@pytest.fixture
def demo_settings(database: dict[str, str], settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    clean(database)
    monkeypatch.setattr(demo, "get_settings", lambda: settings)
    return settings


def _status(database: dict[str, str], incident_id: str) -> Any:
    return owner_exec(database, "SELECT status FROM incidents WHERE id = %s", (incident_id,))[0][0]


def test_back_to_back_runs_each_raise_a_fresh_high_incident(demo_settings: Settings, database: dict[str, str]) -> None:
    first = demo.incident(Kind.OVERHEATING, ORG, None)
    second = demo.incident(Kind.OVERHEATING, ORG, None)

    for result in (first, second):
        assert result["severity"] == "HIGH", result
        assert result["agent_requested"] is True, "a HIGH incident must request an agent investigation"
    assert second["incident_id"] != first["incident_id"]
    assert second["asset_tag"] != first["asset_tag"], "the second run must pick a machine whose window is free"
    # The second run closed the first run's demo state, with audit events.
    assert _status(database, first["incident_id"]) == "RESOLVED"
    assert second["reset"]["incidents"] == 1

    # Every reading is stored, so the agent's history tool sees the fault, not one sample a minute.
    peak, n = owner_exec(
        database,
        "SELECT max(value), count(*) FROM ts_readings WHERE machine_id = %s AND sensor_type = 'TEMPERATURE'",
        (second["machine_id"],),
    )[0]
    assert n >= demo.DURATION_S - 5
    spec = next(m for m in seeded_fleet(database["owner"]) if str(m.info.machine_id) == second["machine_id"])
    assert peak > spec.info.envelopes["TEMPERATURE"].max_crit


def test_overlapping_window_fails_loudly(demo_settings: Settings) -> None:
    first = demo.incident(Kind.OVERHEATING, ORG, None)
    with pytest.raises(SystemExit, match=r"retry in \d+ s"):
        demo.incident(Kind.OVERHEATING, ORG, first["asset_tag"])


def test_unknown_machine_is_rejected(demo_settings: Settings) -> None:
    with pytest.raises(SystemExit, match="not on the demo line"):
        demo.incident(Kind.OVERHEATING, ORG, "NO-SUCH-TAG")


def test_seed_reset_reaches_every_tenant_table(database: dict[str, str]) -> None:
    """``fp-seed --reset`` truncates with CASCADE, which only reaches tables with a foreign key to a reset table.
    Ids are deterministic across reseeds, so any tenant table it misses keeps rows that collide with new data."""
    from factorypulse.seed.generator import RESET_TABLES

    unreachable = {
        r[0]
        for r in owner_exec(
            database,
            """SELECT c.table_name FROM information_schema.columns c
               WHERE c.table_schema = 'public' AND c.column_name = 'organization_id'
                 AND NOT EXISTS (SELECT 1 FROM information_schema.table_constraints tc
                                 WHERE tc.table_name = c.table_name AND tc.constraint_type = 'FOREIGN KEY')""",
        )
    }
    assert unreachable - set(RESET_TABLES) == set()
