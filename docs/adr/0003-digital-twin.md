# ADR-0003: Application-level digital twin (Azure Digital Twins deferred)

* Status: Proposed · Date: 2026-12-08

## Context
The twin must model Organization → Factory → Line → Machine → Sensor plus process relationships (FEEDS, DEPENDS_ON, SHARES_UTILITY), with live state shown in the UI. PostgreSQL already holds the hierarchy (with `ltree` scope paths) and `machine_state`. Azure Digital Twins (ADT) would be a second source of truth needing synchronization, its own RBAC model and extra cost.

## Decision
Implement the twin in PostgreSQL (`equipment_relationships`, `machine_state`) behind `GET /twin/graph`, and provide a **DTDL v3-compatible export** (`GET /twin/export?format=dtdl`).

## Consequences
* One source of truth, the same RLS and authorization, no sync lag.
* Migrating to ADT later means importing the DTDL export and adding a sync consumer.
* Graph traversals are shallow (bounded depth), which suits recursive CTEs or `ltree`.
