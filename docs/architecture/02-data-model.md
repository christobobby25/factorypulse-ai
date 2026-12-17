# 02 — Data Model

Status: **Draft for review (Milestone 0)**

PostgreSQL 16 (Azure Database for PostgreSQL Flexible Server) holds **transactional business data**. Azure Data Explorer holds **time-series telemetry** (see §8). Required extensions are `ltree`, `pgcrypto` and `btree_gist`. On Azure they must be allow-listed via the `azure.extensions` server parameter.

## 1. Conventions

* Primary keys are `uuid` (UUIDv7, generated in the application, so they sort by time).
* Every organization-owned table has `organization_id uuid NOT NULL`, plus `UNIQUE (organization_id, id)`.
* **Composite tenant foreign keys.** Child tables reference parents as `FOREIGN KEY (organization_id, parent_id) REFERENCES parent (organization_id, id)`. A row can then never point at another tenant's row, even if application code has a bug.
* Audit columns: `created_at`, `updated_at` (`timestamptz`), `created_by`, `updated_by` (user id or agent principal id), and `version int` for optimistic concurrency (`If-Match` / ETag on the API).
* Soft delete only where business history matters (`archived_at`). Hard deletes are limited to configuration rows.
* Enumerations are PostgreSQL `text` columns with `CHECK` constraints, mirrored as Python `StrEnum`s. This keeps migrations simpler than native enums.
* **M1 implementation notes:** `roles` is keyed by `key` (no surrogate id). A `user_identities` table (no RLS, no grants to the app role, maintained by trigger) lets the API resolve a token's object id to a tenant before context exists, through the `SECURITY DEFINER` function `auth_resolve_identity(oid)`. Platform admins belong to a single *platform operator* organization (`organizations.is_platform_operator`), enforced by trigger. `audit_events` hash chaining is done by a database trigger, so every writer is chained.
* Hierarchy scoping: `factories`, `departments`, `production_lines`, `machines` and `sensors` carry `scope_path ltree` (for example `o_<org>.f_<factory>.d_<dept>.l_<line>.m_<machine>`, with UUID hyphens removed) and a GiST index. Scoped authorization becomes `scope_path <@ :assignment_path`.

## 2. ER diagrams

Split into domains for readability. `organization_id` is present on every table except `permissions` and `roles` (system roles), and is left off most boxes to save space.

### 2.1 Tenancy and identity

```mermaid
erDiagram
  organizations ||--o{ users : "has members"
  organizations ||--o{ role_assignments : scopes
  users ||--o{ role_assignments : holds
  roles ||--o{ role_assignments : granted
  roles ||--o{ role_permissions : includes
  permissions ||--o{ role_permissions : in
  organizations ||--o{ agent_principals : owns

  organizations {
    uuid id PK
    text slug UK
    text name
    text status "ACTIVE|SUSPENDED"
    jsonb settings "budgets, thresholds, timezone"
  }
  users {
    uuid id PK
    uuid organization_id FK
    uuid entra_object_id UK
    text email
    text display_name
    text status "ACTIVE|DISABLED"
    bool is_platform_admin
  }
  roles {
    uuid id PK
    text key UK "plant_manager, ..."
    text name
    bool is_system
  }
  permissions {
    text key PK "resource:action"
    text resource
    text action "read|create|update|delete|approve|execute"
  }
  role_permissions {
    uuid role_id FK
    text permission_key FK
  }
  role_assignments {
    uuid id PK
    uuid organization_id FK
    uuid user_id FK
    uuid role_id FK
    text scope_type "ORG|FACTORY|DEPARTMENT|LINE"
    uuid scope_id
    ltree scope_path
    timestamptz expires_at
  }
  agent_principals {
    uuid id PK
    uuid organization_id FK
    text agent_key
    text_arr allowed_permissions
  }
```

### 2.2 Asset hierarchy and digital twin

```mermaid
erDiagram
  organizations ||--o{ factories : operates
  factories ||--o{ departments : contains
  departments ||--o{ production_lines : contains
  production_lines ||--o{ machines : contains
  machines ||--o{ sensors : instruments
  machine_models ||--o{ machines : "typed by"
  machines ||--|| machine_state : "live state"
  machines ||--o{ equipment_relationships : "source/target"
  machines ||--o{ machine_anomalies : raises
  incidents ||--o{ machine_anomalies : groups

  factories { uuid id PK
    text code
    text name
    text country
    text timezone
    ltree scope_path }
  departments { uuid id PK
    uuid factory_id FK
    text name
    ltree scope_path }
  production_lines { uuid id PK
    uuid department_id FK
    text code
    text product_family
    int target_units_per_hour
    ltree scope_path }
  machine_models { uuid id PK
    text manufacturer
    text model
    text machine_type "CNC|PRESS|INJECTION_MOLDER|CONVEYOR|ROBOT|OVEN|PACKAGER"
    jsonb operating_profile "nominal ranges per sensor type" }
  machines { uuid id PK
    uuid line_id FK
    uuid machine_model_id FK
    text asset_tag
    int line_position
    date installed_on
    text criticality "A|B|C"
    ltree scope_path }
  sensors { uuid id PK
    uuid machine_id FK
    text sensor_type "TEMPERATURE|VIBRATION|PRESSURE|RPM|POWER"
    text unit
    numeric sample_hz
    ltree scope_path }
  machine_state { uuid machine_id PK
    text state "RUNNING|IDLE|STOPPED|FAULT|MAINTENANCE|OFFLINE"
    jsonb last_readings
    numeric health_score
    numeric operating_hours
    bigint production_count
    text last_error_code
    bigint last_seq
    timestamptz observed_at }
  equipment_relationships { uuid id PK
    uuid source_machine_id FK
    uuid target_machine_id FK
    text relation "FEEDS|DEPENDS_ON|SHARES_UTILITY" }
  machine_anomalies { uuid id PK
    uuid machine_id FK
    uuid incident_id FK
    text detector
    text anomaly_type
    text severity
    timestamptz window_start
    jsonb evidence
    text dedup_key UK }
  incidents { uuid id PK
    uuid factory_id FK
    uuid line_id FK
    text title
    text status "OPEN|INVESTIGATING|MITIGATING|RESOLVED"
    text severity
    timestamptz opened_at
    timestamptz last_agent_run_at }
```

### 2.3 Production and quality

```mermaid
erDiagram
  production_lines ||--o{ production_orders : schedules
  production_orders ||--o{ production_batches : "produced in"
  production_lines ||--o{ production_metrics : reports
  production_batches ||--o{ quality_inspections : inspected
  quality_inspections ||--o{ defects : finds
  production_batches }o--o{ inventory_items : "consumes (via batch_material_lots)"
  machines ||--o{ defects : "attributed to"

  production_orders { uuid id PK
    text order_number
    uuid line_id FK
    text sku
    int quantity_planned
    int quantity_completed
    timestamptz planned_start
    timestamptz planned_end
    text status "PLANNED|RELEASED|IN_PROGRESS|ON_HOLD|COMPLETED|CANCELLED"
    int priority }
  production_batches { uuid id PK
    uuid production_order_id FK
    text batch_number
    timestamptz started_at
    timestamptz ended_at
    int units_produced
    int units_scrapped }
  production_metrics { uuid id PK
    uuid line_id FK
    timestamptz period_start
    text granularity "HOUR|SHIFT|DAY"
    int units_produced
    int units_target
    numeric availability
    numeric performance
    numeric quality
    numeric oee
    int downtime_minutes }
  quality_inspections { uuid id PK
    uuid batch_id FK
    uuid inspector_user_id FK
    text inspection_type
    int sample_size
    text result "PASS|FAIL|CONDITIONAL"
    timestamptz inspected_at }
  defects { uuid id PK
    uuid inspection_id FK
    uuid machine_id FK
    text defect_code
    text category
    text severity
    int quantity
    text notes "UNTRUSTED free text" }
```

### 2.4 Maintenance

```mermaid
erDiagram
  machines ||--o{ maintenance_work_orders : "subject of"
  technicians ||--o{ maintenance_work_orders : assigned
  users ||--o| technicians : "is"
  incidents ||--o{ maintenance_work_orders : "caused"
  approval_requests ||--o| maintenance_work_orders : "authorized"

  technicians { uuid id PK
    uuid user_id FK
    uuid factory_id FK
    text_arr skills
    text shift
    bool available }
  maintenance_work_orders { uuid id PK
    text wo_number
    uuid machine_id FK
    uuid incident_id FK
    uuid approval_request_id FK
    uuid assigned_technician_id FK
    text type "PREVENTIVE|CORRECTIVE|PREDICTIVE|INSPECTION"
    text priority "P1|P2|P3|P4"
    text status "REQUESTED|APPROVED|SCHEDULED|IN_PROGRESS|COMPLETED|CANCELLED"
    text description
    timestamptz due_at
    timestamptz completed_at
    text resolution_notes
    numeric labor_hours }
```

### 2.5 Supply chain and inventory

```mermaid
erDiagram
  suppliers ||--o{ purchase_orders : fulfils
  purchase_orders ||--o{ purchase_order_lines : contains
  inventory_items ||--o{ purchase_order_lines : ordered
  inventory_items ||--o{ inventory_movements : moves
  factories ||--o{ inventory_items : stocks
  suppliers ||--o{ inventory_items : "preferred for"

  suppliers { uuid id PK
    text code
    text name
    text country
    text status "ACTIVE|AT_RISK|DISRUPTED|INACTIVE"
    numeric on_time_delivery_rate
    numeric quality_rating
    int lead_time_days }
  purchase_orders { uuid id PK
    text po_number
    uuid supplier_id FK
    uuid factory_id FK
    uuid approval_request_id FK
    text status "DRAFT|PENDING_APPROVAL|APPROVED|SENT|PARTIALLY_RECEIVED|RECEIVED|CANCELLED|DELAYED"
    numeric total_amount
    text currency
    date expected_delivery
    date promised_delivery }
  purchase_order_lines { uuid id PK
    uuid purchase_order_id FK
    uuid inventory_item_id FK
    numeric quantity
    numeric unit_price }
  inventory_items { uuid id PK
    uuid factory_id FK
    text sku
    text description
    text item_type "RAW_MATERIAL|COMPONENT|SPARE_PART|FINISHED_GOOD"
    text lot_number
    numeric quantity_on_hand
    numeric quantity_reserved
    numeric reorder_point
    numeric safety_stock
    uuid preferred_supplier_id FK }
  inventory_movements { uuid id PK
    uuid inventory_item_id FK
    text movement_type "RECEIPT|ISSUE|ADJUSTMENT|TRANSFER|SCRAP"
    numeric quantity_delta
    text reference_type
    uuid reference_id
    uuid approval_request_id FK
    timestamptz occurred_at }
```

**As built (M5), deviations from the diagrams above** (migration `0006_operations_domains`):

* **Lots are their own table.** `material_lots (inventory_item_id, supplier_id, lot_number, received_at, quantity_received)` replaces `inventory_items.lot_number`: one item has many lots, from different suppliers, and quality traceability needs the lot's supplier rather than the item's preferred one. `batch_material_lots` is keyed `(organization_id, batch_id, lot_id)`, and `defects.lot_id` points at the lot. The defects-by-lot query in §6 therefore joins `material_lots` and takes the supplier from the lot.
* `inventory_items` gains `unit_cost` (valuing adjustments and purchase requests) and `daily_usage` (the stock-out projection). `inventory_movements` records `quantity_after` and a unique `approval_request_id`, so an approved adjustment executes at most once; `purchase_orders.approval_request_id` is unique for the same reason.
* `production_orders` gains `due_at` and `priority` (1–5); `quality_inspections` stores `defective_units`.
* `integration_events (source, external_id, event_type, result)` with `UNIQUE (organization_id, source, external_id)` makes the ERP/MES feed idempotent.
* `incidents` gains `category` (`EQUIPMENT`, `QUALITY`, `SUPPLY`, `PRODUCTION`) and `details jsonb` (business-rule evidence). `approval_requests` gains a generic target (`target_type`, `target_id`, replacing the machine-only link), `amount` and `policy jsonb`: the limit and plant-manager rules fixed when the request is submitted.
* `production_metrics` is written only by the worker role (`fp_worker`); `fp_app` may read it. The rollup timer lists tenants through the `SECURITY DEFINER` function `tenant_ids()` and then works under each tenant's RLS context.
* **M7, no schema change:** the same timer derives `SHIFT` and `DAY` rows from the `HOUR` rows of the last 25 hours. Periods are factory-local (shifts start 06:00, 14:00 and 22:00; days at local midnight, from `factories.timezone`); units, scrap and downtime are summed, availability is the mean of the hours, performance is weighted by `availability × target`, and quality and OEE are derived from the sums. Rows use the existing unique key, so reruns are idempotent. The seed (`fp-seed --history-days`, default 14) writes synthetic hourly history, including one slow line and one degrading line, so the dashboards have trends before any live production.

### 2.6 Agents, approvals, audit, messaging

```mermaid
erDiagram
  agent_definitions ||--o{ agent_runs : "versioned by"
  agent_runs ||--o{ agent_steps : contains
  agent_runs ||--o{ approval_requests : proposes
  agent_runs ||--o{ agent_runs : "parent (supervisor)"
  approval_requests ||--o{ approval_decisions : receives
  incidents ||--o{ agent_runs : investigates

  agent_definitions { uuid id PK
    text agent_key "orchestrator|production|maintenance|quality|supply_chain"
    text version "semver"
    text model_deployment
    text prompt_sha256
    text_arr tool_keys
    jsonb limits "max_steps, timeout_s, max_tokens"
    bool active }
  agent_runs { uuid id PK
    uuid agent_definition_id FK
    uuid parent_run_id FK
    uuid incident_id FK
    text trigger "INCIDENT|USER|SCHEDULE"
    uuid initiated_by_user_id FK
    uuid agent_principal_id FK
    text status "QUEUED|RUNNING|SUCCEEDED|FAILED|TIMED_OUT|CANCELLED|BUDGET_EXCEEDED"
    text idempotency_key UK
    jsonb input
    jsonb output "structured findings"
    int prompt_tokens
    int completion_tokens
    numeric cost_usd
    text trace_id
    timestamptz started_at
    timestamptz ended_at }
  agent_steps { uuid id PK
    uuid agent_run_id FK
    int seq
    text kind "MODEL_CALL|TOOL_CALL|HANDOFF|GUARDRAIL"
    text tool_key
    jsonb arguments
    jsonb result_summary
    text authz_decision "ALLOW|DENY"
    int latency_ms
    text error }
  approval_requests { uuid id PK
    text action_type "MACHINE_SHUTDOWN|MAINTENANCE_WORK_ORDER|SCHEDULE_CHANGE|PURCHASE_REQUEST|INVENTORY_ADJUSTMENT"
    ltree scope_path
    jsonb payload "validated per action_type"
    text status "PENDING|APPROVED|REJECTED|EXPIRED|EXECUTED|EXECUTION_FAILED|CANCELLED"
    text risk_level
    int required_approvals
    uuid requested_by_user_id FK
    uuid proposed_by_agent_run_id FK
    uuid initiating_user_id FK
    text justification
    timestamptz expires_at
    text idempotency_key UK
    timestamptz executed_at
    jsonb execution_result }
  approval_decisions { uuid id PK
    uuid approval_request_id FK
    uuid decided_by_user_id FK
    text decision "APPROVE|REJECT"
    text comment
    timestamptz decided_at }
  audit_events { bigint id PK
    uuid organization_id
    timestamptz occurred_at
    text actor_type "USER|AGENT|SYSTEM|PLATFORM_ADMIN"
    uuid actor_id
    text action
    text resource_type
    uuid resource_id
    text outcome "SUCCESS|DENIED|ERROR"
    jsonb details
    text trace_id
    bytea prev_hash
    bytea hash }
  outbox_events { uuid id PK
    text topic
    jsonb envelope
    timestamptz published_at }
  processed_messages { text consumer PK
    text message_id PK
    timestamptz processed_at }
```

**As built (M8)**, migration `0008_administration`:

* `simulator_runs` (tenant table, forced RLS, `scope_path` of the factory or the organization): `scenario`, `seed`, `duration_s` (60–86400), `line_limit`, `status` (`QUEUED → RUNNING → COMPLETED`, or `STOPPING → STOPPED`, or `FAILED`), `requested_by`, `stop_requested_by`, progress (`machines`, `messages_sent`, `simulated_s`, `heartbeat_at`), `runner`, `error` and timestamps. A composite FK to `factories`; the partial unique index `simulator_runs_one_active` (on `organization_id` where the status is QUEUED, RUNNING or STOPPING) allows one active run per organization, and the API maps its violation to `409`. `fp_app` may `SELECT, INSERT, UPDATE`; there is no `DELETE`.
* `simulator_claim_run(runner, stale_s)` (`SECURITY DEFINER`, granted to `fp_worker`): first marks RUNNING or STOPPING runs whose heartbeat is older than `stale_s` as FAILED (they are not restarted, so telemetry is never sent twice), then claims the oldest QUEUED run of any organization with `FOR UPDATE SKIP LOCKED`. The runner then reads the run and its fleet under that organization's RLS context.
* `worker_heartbeats (worker, instance)`: a platform table (no organization) that every `fp-worker` process upserts every 30 s and deletes on shutdown. `fp_app` may read it for System Monitoring; only `fp_worker` writes it.
* `bus_queue_stats()` and `bus_dead_letters(max_rows)` (`SECURITY DEFINER`, granted to `fp_app`): queue depth and dead letters of the Postgres bus, filtered to `app_current_org()`, because `bus_messages` itself has no RLS and is not granted to `fp_app`.
* `ts_minute_brin`: a BRIN index on `ts_minute (minute)`, for the hourly readings series of `GET /system/metrics/summary`.

**As built (M9)**, migration `0009_hardening`:

* `notifications` (tenant table, forced RLS): `user_id` (composite FK to `users` in the same organization), `kind` (`INCIDENT`, `APPROVAL_REQUESTED`, `APPROVAL_DECIDED`, `ACTION_EXECUTED`, `ACTION_FAILED`, `BREAK_GLASS`), `severity`, `title`, `body`, `link` (a relative web path), `resource_type`/`resource_id`, `event_id` (the CloudEvent or session that caused it), `created_at`, `read_at`. `UNIQUE (user_id, event_id, kind)` makes redelivery harmless. Indexes for the inbox (`organization_id, user_id, created_at DESC`) and the unread count (partial, `read_at IS NULL`). `fp_app` may `SELECT, INSERT` and update `read_at` only; users read their own rows (an API filter on top of tenant RLS).
* `break_glass_sessions` (tenant table, forced RLS, owned by the *target* organization so its admins see every session): the platform admin's `user_id`, `reason` (20–1000 characters), `ticket`, `started_at`, `expires_at` (at most 4 h after the start, a `CHECK`), `ended_at`, `ended_by`. The partial unique index `break_glass_one_open` allows one open session per admin and organization. `fp_app` may `SELECT, INSERT` and update `ended_at, ended_by` only.
* `break_glass_resolve(session, user)` (`SECURITY DEFINER`): the session's organization and expiry if it is open, unexpired and the user's, so the API can resolve the `X-FP-Break-Glass` header before it switches tenant. `break_glass_mine()`: a platform admin's own sessions across organizations.
* `bus_messages`: status may now be `DISCARDED`; new columns `replay_count`, `resolved_by`, `resolved_at`. `bus_dead_letter(seq)` (detail with the envelope) and `bus_dead_letter_resolve(seq, action, user)` (`REPLAY` → `PENDING` with attempts reset, `DISCARD` → `DISCARDED`), both `SECURITY DEFINER`, filtered to `app_current_org()` and to `DEAD` messages, granted to `fp_app`. `bus_messages` itself stays worker-only.
* The permission catalog gains `system_monitoring:execute` (`sync_catalog`).

**As built (M10)**, from the large-profile benchmarks ([benchmarks](../benchmarks.md)):

* `0010_ingest_counters`: `ts_ingest_minute (organization_id, minute, shard, readings)`, a tenant table under forced RLS. The ts-sink and `fp-sim backfill` add the readings they store. System Monitoring's ingest totals and hourly chart read it instead of summing `ts_minute` for a whole organization (24 hours: 130 s → 8 ms in the large profile). `shard` (0–15) spreads concurrent sink batches over 16 rows per organization and minute. With one row they queued on it, and they deadlocked when two batches took two organizations in opposite order. Writers also take organizations and minutes in sorted order. Readers sum the shards. `fp_app` may `SELECT`; `fp_worker` writes.
* `0011_ts_readings_key`: the key of `ts_readings` is now `(machine_id, sensor_type, ts)`, and the separate `(machine_id, sensor_type, ts)` index is gone. Before, there were two B-trees, the old key `(machine_id, sensor_type, seq)` plus the time index. A replayed message has the same `ts`, so `ON CONFLICT DO NOTHING` still rejects it. With one B-tree, sink capacity rose by a third per replica, replicas scale (2 replicas: 4,600 → 10,000 msg/s), and 51M readings need 3.5 GB of index instead of 9.5 GB.
* The production rollups in `GET /dashboards/summary` and `GET /production-metrics/summary` join metrics to a `MATERIALIZED` line → factory lookup. The planner had estimated the RLS-filtered `factories` at one row and paired every factory with every metric row (organization dashboard: 2.1 s → 0.11 s).

## 3. Key constraints

| Table | Constraint | Purpose |
|---|---|---|
| all tenant tables | `UNIQUE (organization_id, id)` | Target for composite tenant FKs |
| `machines` | `UNIQUE (organization_id, asset_tag)` | Business key |
| `sensors` | `UNIQUE (machine_id, sensor_type, ordinal)` | One logical channel per slot |
| `machine_anomalies` | `UNIQUE (organization_id, dedup_key)` where `dedup_key = machine_id:detector:window_start` | Duplicate-event protection |
| `approval_decisions` | `UNIQUE (approval_request_id, decided_by_user_id)` | One vote per approver |
| `approval_decisions` | trigger: `decided_by_user_id <> requested_by_user_id AND <> initiating_user_id` (for high-risk types) | Separation of duties, in the DB as well as the API |
| `approval_requests` | `CHECK (requested_by_user_id IS NOT NULL OR proposed_by_agent_run_id IS NOT NULL)` | Every request has an accountable origin |
| `approval_requests` | partial unique index on `idempotency_key` | Agent retries cannot create duplicate requests |
| `agent_runs` | `UNIQUE (idempotency_key)` | e.g. `incident:<id>:<window>` stops duplicate auto runs |
| `inventory_items` | `CHECK (quantity_on_hand >= 0 AND quantity_reserved >= 0)` | Invariants |
| `audit_events` | `REVOKE UPDATE, DELETE` from the app role; hash chain per org | Tamper evidence |
| `production_metrics` | `UNIQUE (organization_id, line_id, granularity, period_start)` | Idempotent rollups |

## 4. Row-level security

Database roles:

| Role | Used by | Properties |
|---|---|---|
| `fp_owner` | Alembic migrations only | Owns tables; not used at runtime |
| `fp_app` | api, mcp-server, agent-worker, executor, correlator | `NOSUPERUSER NOBYPASSRLS`; RLS applies (`FORCE ROW LEVEL SECURITY` on every tenant table) |
| `fp_ingest` | stream-processor | `INSERT/UPDATE` on `machine_state` only (plus a `SELECT` on `machine_models` profiles via a `SECURITY DEFINER` function) |
| `fp_readonly` | analytics, auditors' SQL access | `SELECT` only; RLS applies |

On Azure, each workload connects with **Entra authentication via its managed identity**, which maps to one of these roles. There are no passwords.

Every request runs inside a transaction that sets tenant context:

```sql
SELECT set_config('app.org_id',  :org_id,  true);   -- true = transaction-local (SET LOCAL)
SELECT set_config('app.user_id', :user_id, true);
SELECT set_config('app.actor_type', :actor_type, true);
```

Transaction-local settings are required: PgBouncer (built into Flexible Server) in transaction pooling mode would leak session-level settings between requests.

Policy template, applied by a migration helper to every tenant table:

```sql
ALTER TABLE machines ENABLE ROW LEVEL SECURITY;
ALTER TABLE machines FORCE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON machines
  USING      (organization_id = current_setting('app.org_id', true)::uuid)
  WITH CHECK (organization_id = current_setting('app.org_id', true)::uuid);
```

* With no context set, `current_setting(..., true)` returns NULL, so **zero rows** are visible (fail closed).
* RLS enforces only the **tenant** boundary. Factory/department/line scoping is enforced by the authorization engine (doc 03), which adds a `scope_path <@ ANY(:allowed_paths)` predicate to queries. Keeping RLS simple keeps it fast and easy to audit.
* Platform admins have no tenant data access through `fp_app`. Break-glass access uses a separate, alerted, time-boxed procedure (documented in M9).

## 5. Indexes (initial)

```sql
-- hierarchy & scoping
CREATE INDEX ON machines USING gist (scope_path);
CREATE INDEX ON machines (organization_id, line_id);
CREATE INDEX ON sensors (organization_id, machine_id);
-- operational lists (cursor pagination on (created_at, id))
CREATE INDEX ON maintenance_work_orders (organization_id, status, due_at);
CREATE INDEX ON maintenance_work_orders (organization_id, machine_id, created_at DESC);
CREATE INDEX ON approval_requests (organization_id, status, expires_at) WHERE status = 'PENDING';
CREATE INDEX ON approval_requests USING gist (scope_path);
CREATE INDEX ON machine_anomalies (organization_id, machine_id, window_start DESC);
CREATE INDEX ON incidents (organization_id, status, severity, opened_at DESC);
CREATE INDEX ON production_metrics (organization_id, line_id, granularity, period_start DESC);
CREATE INDEX ON defects (organization_id, machine_id, created_at DESC);
CREATE INDEX ON inventory_items (organization_id, factory_id) WHERE quantity_on_hand <= reorder_point;
CREATE INDEX ON purchase_orders (organization_id, status, expected_delivery);
CREATE INDEX ON agent_runs (organization_id, started_at DESC);
CREATE INDEX ON audit_events (organization_id, occurred_at DESC);
CREATE INDEX ON audit_events (organization_id, resource_type, resource_id);
CREATE INDEX ON outbox_events (published_at) WHERE published_at IS NULL;
```

`audit_events` and `agent_steps` are **range-partitioned by month** (declarative partitioning) once volume justifies it (M10).

## 6. Sample queries

Lines below target in the last 24 hours, inside the caller's allowed scopes:

```sql
SELECT pl.code, sum(pm.units_produced) AS produced, sum(pm.units_target) AS target,
       round(100.0 * sum(pm.units_produced) / nullif(sum(pm.units_target),0), 1) AS attainment_pct
FROM production_metrics pm
JOIN production_lines pl ON pl.organization_id = pm.organization_id AND pl.id = pm.line_id
WHERE pm.granularity = 'HOUR'
  AND pm.period_start >= now() - interval '24 hours'
  AND pl.scope_path <@ ANY(:allowed_paths::ltree[])
GROUP BY pl.code
HAVING sum(pm.units_produced) < 0.9 * sum(pm.units_target)
ORDER BY attainment_pct;
```

Defects correlated with material lots for one machine (quality agent):

```sql
-- As built (M5): the lot is recorded on the defect, and the supplier comes from the lot
SELECT ml.lot_number, s.name AS supplier, count(*) AS defect_events, sum(d.quantity) AS defect_units
FROM defects d
JOIN material_lots ml ON ml.organization_id = d.organization_id AND ml.id = d.lot_id
LEFT JOIN suppliers s ON s.organization_id = ml.organization_id AND s.id = ml.supplier_id
WHERE d.machine_id = :machine_id AND d.detected_at >= now() - interval '14 days'
GROUP BY ml.lot_number, s.name
ORDER BY defect_units DESC;
```

Items at risk of stock-out before their open POs arrive:

```sql
SELECT ii.sku, ii.quantity_on_hand - ii.quantity_reserved AS available, ii.safety_stock,
       min(po.expected_delivery) AS next_delivery, bool_or(sup.status IN ('AT_RISK','DISRUPTED')) AS supplier_risk
FROM inventory_items ii
LEFT JOIN purchase_order_lines pol ON pol.organization_id = ii.organization_id AND pol.inventory_item_id = ii.id
LEFT JOIN purchase_orders po ON po.organization_id = pol.organization_id AND po.id = pol.purchase_order_id
     AND po.status IN ('APPROVED','SENT','PARTIALLY_RECEIVED','DELAYED')
LEFT JOIN suppliers sup ON sup.organization_id = po.organization_id AND sup.id = po.supplier_id
WHERE ii.quantity_on_hand - ii.quantity_reserved <= ii.safety_stock
GROUP BY ii.id;
```

## 7. Migrations

* Alembic with **hand-written** migrations (autogenerate output is only a starting point). RLS policies, grants and triggers live in migrations.
* Migration CI check: `upgrade head → downgrade base → upgrade head` against a disposable Postgres container, followed by an **RLS coverage test** that fails if any table with an `organization_id` column lacks `FORCE ROW LEVEL SECURITY` and a `tenant_isolation` policy.
* Prod migrations run as a Container Apps Job before app rollout (expand → migrate → contract for breaking changes).

## 8. Azure Data Explorer schema

Database `factorypulse`, one database for all tenants, with `OrgId` on every table and an ADX **row-level security policy** keyed on the calling principal's org claim. The API also always injects `OrgId` through stored functions. **No free-form KQL** is accepted from users or agents; they call parameterised stored functions.

```kusto
.create table TelemetryRaw (
  EventId: guid, OrgId: guid, FactoryId: guid, LineId: guid, MachineId: guid,
  Seq: long, Ts: datetime, State: string, OperatingHours: real, ProductionCount: long,
  ErrorCode: string, Readings: dynamic, EnqueuedAt: datetime)

.create table Telemetry (   // one row per sensor reading, populated by update policy
  OrgId: guid, FactoryId: guid, LineId: guid, MachineId: guid, SensorId: guid,
  SensorType: string, Ts: datetime, Value: real, Unit: string, Quality: string,
  State: string, ErrorCode: string, EventId: guid)

.create function ExpandTelemetry() {
  TelemetryRaw | mv-expand r = Readings
  | project OrgId, FactoryId, LineId, MachineId, SensorId = toguid(r.sensor_id),
            SensorType = tostring(r.type), Ts, Value = toreal(r.value), Unit = tostring(r.unit),
            Quality = tostring(r.quality), State, ErrorCode, EventId }

.alter table Telemetry policy update
  @'[{"Source":"TelemetryRaw","Query":"ExpandTelemetry()","IsEnabled":true,"IsTransactional":true}]'

// duplicate protection: at-least-once ingestion, deduplicated view
.create materialized-view with (lookback=6h) TelemetryDedup on table Telemetry
  { Telemetry | summarize take_any(*) by EventId, SensorId }

.create materialized-view Telemetry1m on materialized-view TelemetryDedup
  { TelemetryDedup | summarize Avg=avg(Value), Min=min(Value), Max=max(Value), P95=percentile(Value,95), N=count()
      by OrgId, MachineId, SensorType, bin(Ts, 1m) }

.create table AnomalyScores (OrgId: guid, MachineId: guid, SensorType: string, Ts: datetime, Score: real, Detector: string)
```

Retention: `TelemetryRaw` 7 days, `Telemetry` 90 days hot cache 14 days, `Telemetry1m` 2 years. Long-term raw history lives as Parquet in ADLS Gen2 (Event Hubs Capture) and can be queried through ADX external tables.

Query functions exposed to the API: `MachineSeries(org, machine, sensorType, from, to, bin)`, `MachineLatest(org, machines)`, `LineHealth(org, line, from, to)`, `TopAnomalousMachines(org, factory, from, to, n)`.
