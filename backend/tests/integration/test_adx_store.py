"""ADX time-series store against Kustainer (the ADX emulator). It runs on x86 only, so this suite runs in CI
(job ``adx``) and is skipped elsewhere unless ``FP_KUSTO_URI`` points at a Kustainer, e.g.
``docker run -e ACCEPT_EULA=Y -p 8080:8080 mcr.microsoft.com/azuredataexplorer/kustainer-linux`` on x86.

Expected values are computed in Python from the same simulated messages, so the KQL functions are checked
against an independent implementation, including at-least-once duplicates and tenant isolation."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from factorypulse.events.models import MachineTelemetry
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.fleet import synthetic_fleet
from factorypulse.simulator.scenarios import Injection, Kind

KUSTO_URI = os.environ.get("FP_KUSTO_URI")
pytestmark = [
    pytest.mark.kusto,
    pytest.mark.skipif(not KUSTO_URI, reason="FP_KUSTO_URI not set (Kustainer runs on x86 CI)"),
]
START = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def adx() -> Iterator[Any]:
    from azure.kusto.data import KustoClient, KustoConnectionStringBuilder

    from factorypulse.timeseries.adx import AdxTimeSeriesStore

    assert KUSTO_URI
    db = f"fp_test_{uuid.uuid4().hex[:8]}"
    client = KustoClient(KustoConnectionStringBuilder.with_no_authentication(KUSTO_URI))
    client.execute_mgmt("NetDefaultDB", f".create database {db} volatile")
    store = AdxTimeSeriesStore(client, db)
    asyncio.run(store.ensure_schema())
    asyncio.run(store.ensure_schema())  # idempotent: a redeploy re-applies the script
    yield store
    client.execute_mgmt("NetDefaultDB", f".drop database {db} ifexists")


@pytest.fixture(scope="module")
def data(adx: Any) -> dict[str, Any]:
    fleet = synthetic_fleet()
    line = fleet[0].info.line_id
    on_line = [m for m in fleet if m.info.line_id == line][:3]
    target = on_line[0]
    sim = Simulator(
        on_line, seed=3, start=START, injections=[Injection(Kind.SUDDEN_FAILURE, 60, 600, [target.info.machine_id])]
    )
    messages: list[MachineTelemetry] = [m for t in sim.ticks(180) for m in t.messages]
    asyncio.run(adx.write(None, messages))
    asyncio.run(adx.write(None, messages[:50]))  # redelivered: must not change any result
    return {"messages": messages, "line": line, "org": target.info.org_id, "target": target.info.machine_id}


def _readings(messages: list[MachineTelemetry], machine: uuid.UUID, sensor: str) -> list[tuple[datetime, float]]:
    return [
        (m.ts, r.value)
        for m in messages
        if m.machine_id == machine
        for r in m.readings
        if r.type == sensor and r.quality.value != "BAD"
    ]


def test_series_matches_the_raw_readings(adx: Any, data: dict[str, Any]) -> None:
    points = asyncio.run(
        adx.series(None, data["org"], data["target"], "TEMPERATURE", START, START + timedelta(minutes=3), 60)
    )
    raw = _readings(data["messages"], data["target"], "TEMPERATURE")
    assert len(points) == 3
    for p in points:
        bucket = [v for ts, v in raw if p.ts <= ts < p.ts + timedelta(minutes=1)]
        assert p.n == len(bucket)
        assert p.avg == pytest.approx(sum(bucket) / len(bucket))
        assert (p.min, p.max) == (pytest.approx(min(bucket)), pytest.approx(max(bucket)))


def test_line_health_matches_an_independent_computation(adx: Any, data: dict[str, Any]) -> None:
    health = asyncio.run(adx.line_health(None, data["org"], data["line"], START, START + timedelta(minutes=3)))
    assert len(health) == 3
    for h in health:
        msgs = [m for m in data["messages"] if m.machine_id == h.machine_id]
        assert h.messages == len(msgs)
        assert h.availability == pytest.approx(sum(m.state == "RUNNING" for m in msgs) / len(msgs))
        assert h.max_temperature == pytest.approx(max(v for _, v in _readings(msgs, h.machine_id, "TEMPERATURE")))
    target = next(h for h in health if h.machine_id == data["target"])
    assert target.availability is not None and target.availability < 0.5


def test_queries_are_tenant_scoped(adx: Any, data: dict[str, Any]) -> None:
    other_org = uuid.uuid4()
    assert asyncio.run(adx.line_health(None, other_org, data["line"], START, START + timedelta(minutes=3))) == []
    assert (
        asyncio.run(adx.series(None, other_org, data["target"], "TEMPERATURE", START, START + timedelta(minutes=3), 60))
        == []
    )
