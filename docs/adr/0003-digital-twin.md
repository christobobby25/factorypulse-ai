# ADR-0003: Application-level digital twin (Azure Digital Twins deferred)

* Status: Accepted · Date: 2026-12-08 · Implemented in M7 (2026-12-11)

## Context
The twin must model Organization → Factory → Line → Machine → Sensor plus process relationships (FEEDS, DEPENDS_ON, SHARES_UTILITY), with live state shown in the UI. PostgreSQL already holds the hierarchy (with `ltree` scope paths) and `machine_state`. Azure Digital Twins (ADT) would be a second source of truth needing synchronization, its own RBAC model and extra cost.

## Decision
Implement the twin in PostgreSQL (`equipment_relationships`, `machine_state`) behind `GET /twin/graph`, and provide a **DTDL v3-compatible export** (`GET /twin/export?format=dtdl`).

## Consequences
* One source of truth, the same RLS and authorization, no sync lag.
* Migrating to ADT later means importing the DTDL export and adding a sync consumer.
* Graph traversals are shallow (bounded depth), which suits recursive CTEs or `ltree`.

## As built (M7)
* `GET /twin/graph` reads `factories`, `departments`, `production_lines`, `machines` (and optionally `sensors`), `equipment_relationships` and `machine_state` directly; there is no twin table. It follows the hierarchy read rule: nodes inside the caller's `asset:read` scopes are returned, their ancestors only as `context_only` nodes, and live state only with `telemetry:read`.
* `GET /twin/export?format=dtdl` returns DTDL v3 interfaces (`dtmi:factorypulse:Organization;1` … `Sensor;1`, live state as Machine properties) plus twins and relationships in the Azure Digital Twins import-job shape. The export was checked for structure, not imported into ADT (zero cost, ADR-0007).
* The web view lays machines out in one lane per line, in `line_position` order, with FEEDS, DEPENDS_ON and SHARES_UTILITY drawn between them and live state refreshed every 15 s.
