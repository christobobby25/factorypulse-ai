"""SSE live updates: scoped, tenant-filtered, de-duplicated."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from factorypulse.api.routers.stream import _poll
from factorypulse.core.config import Settings
from factorypulse.core.db import Database
from factorypulse.domain.context import load_principal
from tests.agent_support import owner_exec

pytestmark = pytest.mark.db
API = "/api/v1"


def _principal_poll(settings: Settings, oid: str, topics: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    async def main() -> tuple[dict[str, Any], dict[str, Any]]:
        db = Database(settings)
        try:
            async with db.sessionmaker() as s, s.begin():
                principal = await load_principal(s, __import__("uuid").UUID(oid))
            seen: dict[Any, Any] = {}
            async with db.transaction(org_id=principal.org_id, user_id=principal.user_id) as s:
                from sqlalchemy import func, select

                now = (await s.execute(select(func.now()))).scalar_one()
                first = await _poll(s, principal, topics, now - timedelta(days=3650), seen)
                second = await _poll(s, principal, topics, now - timedelta(days=3650), seen)
            return first, second
        finally:
            await db.dispose()

    return asyncio.run(main())


def _telemetry(database: dict[str, str]) -> None:
    """30 s of telemetry for every seeded machine of both tenants, so machine_state has rows."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from tests.streaming_support import run, seeded_fleet, simulate

    fleet = seeded_fleet(database["owner"]) + seeded_fleet(database["owner"], "borealis-components")

    async def body(sm: async_sessionmaker[AsyncSession]) -> None:
        await simulate(sm, fleet, [], 30, start=datetime.now(UTC) - timedelta(seconds=30))

    run(database["worker"], body)


def test_poll_is_scoped_and_deduplicated(
    settings: Settings, user_of: Callable[..., dict[str, Any]], database: dict[str, str]
) -> None:
    _telemetry(database)
    owner_exec(database, "UPDATE machine_state SET updated_at = now()")
    tech = user_of("maintenance_technician")
    first, second = _principal_poll(settings, tech["oid"], ["machine_state"])
    states = first.get("machine_state", [])
    assert states
    line_paths = owner_exec(
        database,
        "SELECT m.id::text FROM machines m JOIN role_assignments ra ON m.scope_path <@ ra.scope_path "
        "WHERE ra.user_id = %s",
        (tech["user_id"],),
    )
    allowed = {r[0] for r in line_paths}
    assert {str(s["machine_id"]) for s in states} <= allowed
    assert second == {}  # nothing changed → nothing re-sent
    other = user_of("maintenance_manager", org="borealis-components")
    theirs, _ = _principal_poll(settings, other["oid"], ["machine_state"])
    assert theirs.get("machine_state")
    assert not {str(s["machine_id"]) for s in theirs["machine_state"]} & allowed


def test_stream_endpoint_requires_auth_and_known_topics(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    assert client.get(f"{API}/stream").status_code == 401
    assert client.get(f"{API}/stream", params={"topics": "secrets"}, headers=auth("executive")).status_code == 422
    # supply chain managers cannot read telemetry: that topic alone is refused
    r = client.get(f"{API}/stream", params={"topics": "machine_state"}, headers=auth("supply_chain_manager"))
    assert r.status_code == 403


def test_stream_endpoint_emits_ready_event(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    with client.stream(
        "GET", f"{API}/stream", params={"topics": "incidents,approvals"}, headers=auth("executive")
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = []
        for line in r.iter_lines():
            lines.append(line)
            if line.startswith("data:"):
                break
    assert lines[0] == "event: ready"
    assert json.loads(lines[1].removeprefix("data: "))["topics"] == ["incidents", "approvals"]
