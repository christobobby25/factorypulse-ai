"""Azure Data Explorer time-series store (tier C, ``FP_TIMESERIES_BACKEND=adx``; doc 02 §8).

* **Schema:** ``kql/schema.kql``, applied by Terraform (``azurerm_kusto_script``) in Azure and by
  ``ensure_schema()`` against Kustainer in CI. Telemetry lands in ``TelemetryRaw`` and an update policy expands
  it into ``Readings``; duplicates from at-least-once delivery are removed at query time (``DedupedReadings``).
* **Ingestion:** in Azure, ADX ingests straight from Event Hubs (data connection, no ts-sink service).
  ``write()`` uses inline ingestion, which is for tests and small volumes only.
* **Queries:** the stored functions ``MachineSeries`` and ``LineHealth``, called with query parameters (never
  string-built KQL). ADX has no row-level security: every function takes the organization id, and the caller has
  already checked the user's scope in Postgres.

The Kusto client is synchronous; calls run in a worker thread so they never block the event loop.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from azure.kusto.data import ClientRequestProperties, KustoClient, KustoConnectionStringBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.core.config import Settings
from factorypulse.events.models import MachineTelemetry
from factorypulse.timeseries.store import MachineHealth, SeriesPoint

SCHEMA = Path(__file__).with_name("kql") / "schema.kql"


def schema_commands(script: str | None = None) -> list[str]:
    """Split schema.kql into management commands: each starts at a line beginning with ``.``; function bodies
    and continuation lines are indented or start with ``|``/``}``. ``//`` comment lines are dropped."""
    text = script if script is not None else SCHEMA.read_text()
    commands: list[list[str]] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("//"):
            continue
        if line.startswith("."):
            commands.append([line])
        elif commands:
            commands[-1].append(line)
        else:
            raise ValueError(f"schema.kql: text before the first command: {line!r}")
    return ["\n".join(c) for c in commands]


def _params(**values: Any) -> tuple[str, ClientRequestProperties]:
    """A ``declare query_parameters`` header and the matching request properties."""
    props = ClientRequestProperties()  # type: ignore[no-untyped-call]
    decls = []
    for name, (kql_type, value) in values.items():
        decls.append(f"{name}:{kql_type}")
        props.set_parameter(name, value if isinstance(value, str) else str(value))
    return f"declare query_parameters({', '.join(decls)});\n", props


def _kql_datetime(dt: datetime) -> str:
    return dt.isoformat()


class AdxTimeSeriesStore:
    def __init__(self, client: KustoClient, database: str) -> None:
        self.client = client
        self.database = database

    @classmethod
    def from_settings(cls, settings: Settings) -> AdxTimeSeriesStore:
        assert settings.adx_cluster_uri
        uri = settings.adx_cluster_uri
        if uri.startswith("http://"):  # Kustainer (local/CI): no authentication
            kcsb = KustoConnectionStringBuilder.with_no_authentication(uri)
        else:
            from factorypulse.core.azure import credential

            kcsb = KustoConnectionStringBuilder.with_azure_token_credential(uri, credential())
        return cls(KustoClient(kcsb), settings.adx_database)

    # ---------------------------------------------------------- management

    def _mgmt(self, command: str) -> Any:
        return self.client.execute_mgmt(self.database, command)

    async def ensure_schema(self) -> None:
        for command in schema_commands():
            await asyncio.to_thread(self._mgmt, command)

    # ---------------------------------------------------------- writes

    async def write(self, session: AsyncSession, messages: list[MachineTelemetry]) -> int:
        """Inline ingestion into TelemetryRaw (the update policy fills Readings). Tests and small volumes only."""
        if not messages:
            return 0
        lines = "\n".join(m.model_dump_json() for m in messages)
        command = (
            ".ingest inline into table TelemetryRaw with (format='multijson', "
            "ingestionMappingReference='TelemetryRawMapping') <|\n" + lines
        )
        await asyncio.to_thread(self._mgmt, command)
        return sum(len(m.readings) for m in messages)

    # ---------------------------------------------------------- queries

    def _query(self, kql: str, props: ClientRequestProperties) -> list[dict[str, Any]]:
        result = self.client.execute_query(self.database, kql, props)
        table = result.primary_results[0]
        return [row.to_dict() for row in table]

    async def series(
        self,
        session: AsyncSession,
        org_id: uuid.UUID,
        machine_id: uuid.UUID,
        sensor_type: str,
        start: datetime,
        end: datetime,
        bin_seconds: int,
    ) -> list[SeriesPoint]:
        header, props = _params(
            org=("guid", str(org_id)),
            machine=("guid", str(machine_id)),
            sensor=("string", sensor_type),
            from_ts=("datetime", _kql_datetime(start)),
            to_ts=("datetime", _kql_datetime(end)),
            bin_s=("int", bin_seconds),
        )
        rows = await asyncio.to_thread(
            self._query, header + "MachineSeries(org, machine, sensor, from_ts, to_ts, bin_s)", props
        )
        return [
            SeriesPoint(
                ts=r["bin_ts"],
                avg=float(r["avg_value"]),
                min=float(r["min_value"]),
                max=float(r["max_value"]),
                n=int(r["n"]),
            )
            for r in rows
        ]

    async def line_health(
        self, session: AsyncSession, org_id: uuid.UUID, line_id: uuid.UUID, start: datetime, end: datetime
    ) -> list[MachineHealth]:
        header, props = _params(
            org=("guid", str(org_id)),
            line=("guid", str(line_id)),
            from_ts=("datetime", _kql_datetime(start)),
            to_ts=("datetime", _kql_datetime(end)),
        )
        rows = await asyncio.to_thread(self._query, header + "LineHealth(org, line, from_ts, to_ts)", props)
        return [
            MachineHealth(
                machine_id=uuid.UUID(str(r["MachineId"])),
                messages=int(r["messages"]),
                availability=None if r["availability"] is None else float(r["availability"]),
                max_temperature=_num(r.get("max_temperature")),
                max_vibration=_num(r.get("max_vibration")),
            )
            for r in rows
        ]


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN (no matching readings) -> None
