"""schema.kql is applied command by command (Terraform's kusto_script takes it whole; ensure_schema splits it)."""

from __future__ import annotations

import re

from factorypulse.timeseries.adx import _params, schema_commands


def test_schema_splits_into_idempotent_management_commands() -> None:
    commands = schema_commands()
    assert all(c.startswith(".") for c in commands)
    assert all(c.split()[0] in (".create-merge", ".create-or-alter", ".alter", ".alter-merge") for c in commands)
    functions = [c for c in commands if " function " in c]
    names = {re.search(r"\)\s+(\w+)\(", f).group(1) for f in functions}  # type: ignore[union-attr]
    assert names == {"ExpandTelemetry", "DedupedReadings", "MachineSeries", "LineHealth"}
    # One command per entry: no second management command swallowed into the previous one.
    assert all(not ln.startswith(".") for c in commands for ln in c.splitlines()[1:])
    assert sum("policy retention" in c for c in commands) == 2
    for f in functions:  # bodies were not cut at a blank line
        assert f.count("{") == f.count("}")


def test_query_parameters_are_declared_not_interpolated() -> None:
    header, props = _params(org=("guid", "0b2c"), sensor=("string", "TEMPERATURE'; .drop table Readings"))
    assert header == "declare query_parameters(org:guid, sensor:string);\n"
    assert "drop" not in header
    assert "drop" in props.to_json()  # the value travels as a parameter, never as KQL text
