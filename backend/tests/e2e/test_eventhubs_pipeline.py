"""End to end through the Event Hubs emulator: simulator → Event Hubs → stream processor → anomalies →
correlator → incident → agent task, then a full re-send of the same telemetry that must change nothing.

Needs ``docker compose up -d azurite eventhubs``. Skipped when the emulator is unreachable, unless
``FP_REQUIRE_STREAMING=1`` (CI). Uses the ``replay`` consumer group and a throwaway checkpoint container, so it
never disturbs locally running workers.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from azure.eventhub.aio import EventHubProducerClient
from azure.storage.blob.aio import BlobServiceClient

from factorypulse.bus.postgres import PgConsumer
from factorypulse.core.config import Settings
from factorypulse.incidents.correlator import QUEUE, handle_anomaly
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.scenarios import Injection, Kind
from factorypulse.simulator.transports import EventHubTransport
from factorypulse.stream.runner import StreamProcessorService, worker_sessionmaker
from tests.streaming_support import CLEAN_SQL, seeded_fleet

pytestmark = [pytest.mark.db, pytest.mark.streaming]


async def _reachable(settings: Settings) -> bool:
    client = EventHubProducerClient.from_connection_string(
        settings.eventhub_connection_string, eventhub_name=settings.eventhub_name, retry_total=0
    )
    try:
        async with client:
            await asyncio.wait_for(client.get_partition_ids(), timeout=8)
        return True
    except Exception:
        return False


@pytest.fixture
def stream_settings(settings: Settings) -> Settings:
    # A hub of its own: seeded machine ids are the same in every database, so a dev stack listening on `telemetry`
    # would otherwise ingest this test's events into the demo tenant (and raise OFFLINE when they stop).
    s = settings.model_copy(
        update={"checkpoint_container": f"e2e-{uuid.uuid4().hex[:16]}", "eventhub_name": "telemetry-e2e"}
    )
    if not asyncio.run(_reachable(s)):
        if os.environ.get("FP_REQUIRE_STREAMING") == "1":
            pytest.fail("Event Hubs emulator not reachable")
        pytest.skip("Event Hubs emulator not reachable; run `docker compose up -d azurite eventhubs`")
    return s


def _count(conn: psycopg.Connection[Any], sql: str) -> int:
    row = conn.execute(sql).fetchone()
    assert row is not None
    return int(row[0])


def test_eventhubs_pipeline(
    stream_settings: Settings, database: dict[str, str], owner_conn: psycopg.Connection[Any]
) -> None:
    for sql in CLEAN_SQL:
        owner_conn.execute(sql)
    owner_conn.commit()
    fleet = seeded_fleet(database["owner"])
    target = fleet[5]
    start = datetime.now(UTC).replace(microsecond=0)
    sim_ticks = list(
        Simulator(
            fleet, seed=9, start=start, injections=[Injection(Kind.SUDDEN_FAILURE, 10, 60, [target.info.machine_id])]
        ).ticks(40)
    )

    def poll(sql: str, want: int, timeout: float = 45) -> int:
        deadline = time.monotonic() + timeout
        while True:
            owner_conn.rollback()
            n = _count(owner_conn, sql)
            if n >= want or time.monotonic() > deadline:
                return n
            time.sleep(0.5)

    async def main() -> None:
        stop = asyncio.Event()
        processor = StreamProcessorService(
            stream_settings, starting_position=start - timedelta(seconds=5), consumer_group="replay"
        )
        correlator = PgConsumer(worker_sessionmaker(stream_settings), QUEUE, handle_anomaly, idle_sleep_s=0.05)
        tasks = [asyncio.create_task(processor.run(stop)), asyncio.create_task(correlator.run(stop))]
        transport = EventHubTransport(stream_settings.eventhub_connection_string, stream_settings.eventhub_name)
        try:
            await asyncio.sleep(3)  # partition ownership
            for _ in range(2):  # the second pass re-sends identical events (at-least-once delivery)
                for tick in sim_ticks:
                    await transport.send(tick.messages)
                found = await asyncio.to_thread(
                    poll, "SELECT count(*) FROM bus_messages WHERE queue = 'agent-tasks'", 1
                )
                assert found == 1
            # Wait until the processor has consumed the whole duplicate pass (load-independent).
            deadline = time.monotonic() + 60
            while processor.processor.stats.messages < 2 * len(fleet) * len(sim_ticks):
                assert time.monotonic() < deadline, processor.processor.stats
                await asyncio.sleep(0.5)
            await asyncio.sleep(1)  # last persist + correlator pass
        finally:
            await transport.close()
            stop.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            async with BlobServiceClient.from_connection_string(
                stream_settings.checkpoint_storage_connection_string
            ) as blobs:
                await blobs.delete_container(stream_settings.checkpoint_container)
        assert processor.stats["invalid"] == 0
        assert processor.processor.stats.duplicates == len(fleet) * len(sim_ticks)  # the whole second pass

    asyncio.run(main())
    owner_conn.rollback()
    anomalies = owner_conn.execute(
        "SELECT machine_id, anomaly_type, incident_id IS NOT NULL, "
        "extract(epoch FROM detected_at - source_enqueued_at) FROM machine_anomalies"
    ).fetchall()
    assert [(a[0], a[1], a[2]) for a in anomalies] == [(target.info.machine_id, "FAULT", True)]
    # Live latency is measured in docs/validation/M2.md; here only guard against pathological lag (CI runners).
    assert 0 <= anomalies[0][3] < 15, "telemetry enqueued -> anomaly persisted"
    assert _count(owner_conn, "SELECT count(*) FROM incidents") == 1
    assert _count(owner_conn, "SELECT count(*) FROM machine_state") == len(fleet)
