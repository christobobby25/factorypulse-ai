"""M5 exit criterion: scenario evals for each business domain. The healthy baseline must raise nothing, and each
injected problem must open the right incident, naming the right lot or item (doc 08, M5)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import create_engine

from factorypulse.core.config import Settings
from factorypulse.simulator import business

pytestmark = pytest.mark.db
ORG = "borealis-components"  # untouched by the other operations tests, which change acme's stock and suppliers


def _world(database: dict[str, str]) -> business.World:
    engine = create_engine(database["owner"])
    try:
        with engine.connect() as conn:
            return business.load_world(conn, ORG)
    finally:
        engine.dispose()


def _run(settings: Settings, database: dict[str, str], preset: str, seed: int) -> business.BusinessResult:
    world = _world(database)
    events, labels = business.generate(
        world, business.BUSINESS_PRESETS[preset], seed=seed, start=business.default_start(6), hours=6
    )
    return asyncio.run(business.evaluate(settings, world, events, labels))


def test_generation_is_deterministic(settings: Settings, database: dict[str, str]) -> None:  # settings: seeded
    world = _world(database)
    start = business.default_start(6)
    a = business.generate(world, list(business.BusinessKind), seed=3, start=start, hours=6)
    b = business.generate(world, list(business.BusinessKind), seed=3, start=start, hours=6)
    assert a == b
    assert {lb.kind for lb in a[1]} == {k.value for k in business.BusinessKind}


def test_business_scenarios_baseline_then_every_domain(settings: Settings, database: dict[str, str]) -> None:
    healthy = _run(settings, database, "business_healthy", seed=5)
    assert healthy.rejected == []
    assert healthy.incidents == [], healthy.incidents  # no false alarms on the baseline

    mixed = _run(settings, database, "business_mixed", seed=7)
    summary: dict[str, Any] = mixed.summary()
    assert mixed.rejected == [], mixed.rejected
    assert summary["recall"] == 1.0, summary
    assert summary["precision"] == 1.0, [i["title"] for i in mixed.false_positives]
    for kind in business.BusinessKind:
        per = summary["per_kind"][kind.value]
        assert per["recall"] == 1.0 and per["delay_min"]["max"] <= 60, (kind, per)
