# ADR-0004: Shared-schema multi-tenancy with PostgreSQL RLS and composite tenant keys

* Status: Proposed · Date: 2026-12-08

## Context
Strict isolation for many manufacturing organizations, operable by a small team, with a credible defence-in-depth story.

## Decision
* Shared database and schema; `organization_id` on every tenant row.
* `FORCE ROW LEVEL SECURITY` with a `tenant_isolation` policy on every tenant table. Runtime roles have `NOBYPASSRLS`. Tenant context is set **transaction-locally** (`set_config(..., true)`), which keeps it safe with PgBouncer transaction pooling.
* Composite foreign keys `(organization_id, parent_id)` so cross-tenant references are impossible at the schema level.
* RLS enforces the tenant boundary only. Factory/department/line scope is enforced by the authz engine through `ltree` predicates.
* ADX: one database, `OrgId` column, ADX row-level security policy, plus stored query functions only.

## Consequences
* Two independent isolation layers (API authz + RLS); a CI test fails if any tenant table lacks RLS.
* Noisy-neighbour risk is handled by per-org rate limits and budgets. Database-per-tenant remains an option for premium tenants later.
