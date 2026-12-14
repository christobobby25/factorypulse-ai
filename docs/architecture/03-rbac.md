# 03 — Roles, Permissions and Authorization

Status: **Draft for review (Milestone 0)**

## 1. Model

```
Principal (user | agent principal | system)
  └─ RoleAssignment (role, scope_type ∈ {ORG, FACTORY, DEPARTMENT, LINE}, scope_path, expires_at?)
       └─ Role ──< Permission  "resource:action"
```

**Decision rule.** A principal *P* may perform `resource:action` on a target *T* when:

1. *P*'s organization equals *T*'s `organization_id` (also enforced by RLS), **and**
2. some active assignment of *P* grants a role that holds `resource:action`, **and**
3. that assignment's `scope_path` is an ancestor of, or equal to, *T*'s `scope_path` (`T.scope_path <@ A.scope_path`), **and**
4. any **attribute conditions** for the action hold (for example: a technician may update only work orders assigned to them; purchase approvals have amount limits; separation-of-duties rules, §5).

For list endpoints the engine compiles the caller's assignments into an `allowed_paths ltree[]` predicate, so filtering happens in SQL.

**Ancestor visibility (asset metadata only).** Reading the asset hierarchy also shows the *ancestors* of a granted scope (`scope_path <@ ANY(paths) OR scope_path @> ANY(paths)`). A line-scoped technician can therefore see the names of their line's department, factory and the org's machine models, but not sibling lines. This applies to `asset:read` only, never to writes or business data.

**Users visible to scoped readers.** Readers with `user:read` below ORG scope (e.g. a Plant Manager) see users holding an assignment inside their scope. Users outside it answer 404.

The engine is a single Python module (`factorypulse.authz`) used by REST handlers, agent tools, MCP tools and the executor. Every decision, allow or deny, is recorded: denies always go to `audit_events`, allows are sampled into traces.

Actions: **R**ead · **C**reate · **U**pdate · **D**elete · **A**pprove · e**X**ecute (run an agent, run the simulator, or trigger an operational action).

## 2. Roles

| Key | Role | Typical scope | Intent |
|---|---|---|---|
| `platform_admin` | Platform Admin | Platform | Manages organizations and the platform. **No tenant business data by default.** The one exception is a break-glass session (M9): read-only access to one organization with the Auditor's grants, time-boxed (≤ 4 h), with a reason and ticket, notified to the organization's admins and audited per request in its chain ([runbook](../runbooks/break-glass.md)) |
| `org_admin` | Organization Admin | ORG | Users, role assignments, asset hierarchy, org settings |
| `plant_manager` | Plant Manager | FACTORY | Accountable for one plant; high-risk approvals |
| `production_manager` | Production Manager | FACTORY/DEPT/LINE | Orders, schedules, output |
| `maintenance_manager` | Maintenance Manager | FACTORY/DEPT | Work orders, technicians, shutdown approvals |
| `maintenance_technician` | Maintenance Technician | FACTORY/LINE | Executes assigned work |
| `quality_manager` | Quality Manager | FACTORY | Inspections, defects, quality holds |
| `supply_chain_manager` | Supply Chain Manager | ORG/FACTORY | Suppliers, POs, inventory |
| `data_analyst` | Data Analyst | ORG/FACTORY | Read-only analytics; read-only agents |
| `executive` | Executive | ORG | Read-only, aggregated dashboards; read-only agents |
| `auditor` | Auditor | ORG | Read-only on everything, including audit logs and agent traces; cannot act |

## 3. Permission matrix

Legend: letters are granted actions; `—` none; `*` see condition notes. Scope is limited by the assignment (§1).

| Resource (`key`) | Platform Admin | Org Admin | Plant Mgr | Production Mgr | Maint. Mgr | Technician | Quality Mgr | Supply Chain Mgr | Data Analyst | Executive | Auditor |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `organization` | CRUD | RU¹ | R | R | R | R | R | R | R | R | R |
| `user` / `role_assignment` | C² R | CRUD³ | R | — | R | — | — | — | — | — | R |
| `asset` (factory, dept, line, machine, sensor) | — | CRUD | CRU | R | RU⁴ | R | R | R | R | R | R |
| `telemetry` | — | R | R | R | R | R | R | — | R | R⁵ | R |
| `anomaly` / `incident` | — | R | RU | R | RU | R | R | R | R | R | R |
| `production_order` | — | R | CRUD | CRU | R | — | R | R | R | R | R |
| `production_schedule` | — | R | RA | RA*⁶ | R | — | R | R | R | R | R |
| `production_metric` | — | R | R | RC | R | — | R | R | R | R | R |
| `quality_inspection` | — | R | R | R | R | — | CRUD | — | R | R | R |
| `defect` | — | R | R | RC | R | RC | CRUD | R | R | R | R |
| `maintenance_work_order` | — | R | RA | RC⁷ | CRUDA X | RU*⁸ X*⁸ | RC⁷ | — | R | R | R |
| `machine_shutdown` | — | — | RA X | R | RA X | R | — | — | — | — | R |
| `technician` | — | R | R | — | CRUD | R | — | — | — | — | R |
| `supplier` | — | R | R | R | — | — | R | CRUD | R | R | R |
| `purchase_order` | — | RA*⁹ | RA*⁹ | R | RC¹⁰ | — | — | CRUA*⁹ | R | R | R |
| `inventory_item` | — | R | R | R | R | R | R | CRU | R | R | R |
| `inventory_adjustment` | — | — | RA | — | — | — | — | RCA*¹¹ | — | — | R |
| `agent_run` | — | R X | R X | R X | R X | R X¹² | R X | R X | R X¹² | R X¹² | R |
| `approval_request` | — | R | R C | R C | R C | R C | R C | R C | — | R | R |
| `audit_event` | R¹³ | R | — | — | — | — | — | — | — | — | R |
| `simulator` | R X | R X | — | — | — | — | — | — | R | — | — |
| `system_monitoring` | R | R X¹⁴ | — | — | — | — | — | — | R¹⁴ | — | R |
| `integration` ¹⁵ | — | — | — | — | — | — | — | — | — | — | R |

**Condition notes**

1. Own organization only; cannot change `status` (suspension is a platform action).
2. Platform Admin may create an organization and its **first** Org Admin only.
3. Anti-escalation (implemented in M1): requires `role_assignment:create` over the target scope; platform-only roles are never assignable (API check + DB trigger); nobody can create, change or revoke **their own** assignments; each role can only be scoped to its allowed scope types (e.g. `org_admin` only at ORG; API check + DB trigger); the scope must exist, be active and belong to the caller's organization. Admins administer roles without holding the operational rights those roles grant; separation of duties comes from the self-assignment ban.
4. Machine operational fields only (`criticality`, maintenance status); not hierarchy placement.
5. Executives see aggregated telemetry (≥1 min bins). Raw series endpoints deny.
6. Within assigned lines. Changes that affect more than one line, or push an order past its due date, require Plant Manager approval.
7. May **request** work orders (status `REQUESTED`), which go through approval.
8. Only work orders assigned to them; may move status `SCHEDULED → IN_PROGRESS → COMPLETED` and record resolution. The physical execution of a shutdown is out of system scope.
9. Approval limits from `organizations.settings.purchase_approval_limits`. Default: Supply Chain Mgr ≤ 25,000; Plant Mgr ≤ 250,000; Org Admin above that. Above the requester's limit, `required_approvals = 2`.
10. Spare-parts requisitions only (`item_type = SPARE_PART`).
11. Cannot approve an adjustment they created. Adjustments above `inventory_adjustment_value_limit` also need Plant Manager approval.
12. Read-only agent toolsets: tools that propose actions are filtered out for these roles.
13. Platform-level audit events only (org lifecycle, break-glass); not tenant business events.
14. Tenant-scoped health view (queue depth, agent failures, ingestion lag for their org). Execute (Org Admin, M9): replay or discard the organization's dead letters, audited.
15. ERP/MES integration events (M5). Only the **service role** `erp_integration` holds `integration:execute` (post events to `POST /integrations/erp/events`); it is not a human role and has no other grant. It is assigned at ORG scope to a service identity: a seeded one locally, an Entra app registration (client credentials) in Azure. The business changes those events cause (receipts, supplier status, inspections) run through the same domain services, validation and audit trail as a user's.

## 4. Agent principals

Each organization has one agent principal per agent key (`agent:orchestrator`, `agent:maintenance`, …).

* **Effective permissions** of an agent run = `agent_principal.allowed_permissions ∩ initiating_user.permissions(scope)` for user-triggered runs. For incident-triggered runs it is `agent_principal.allowed_permissions` limited to the **incident's factory scope**.
* Agent principals may hold `*:read` and `approval_request:create` for their domain. They **never** hold `*:approve`, `*:delete`, `user:*`, `role_assignment:*` or `audit_event:*`. A migration-level check constraint and a unit test assert this.
* Agents cannot execute actions directly. Execution happens only in `action-executor` after an approval reaches `APPROVED`.

### 4a. Break-glass (M9)

A platform admin who opens a session and sends `X-FP-Break-Glass: <session id>` is given, for that request only, a principal with `actor_type = PLATFORM_ADMIN`, `is_platform_admin = false` (no platform grants inside the tenant) and a single `auditor` assignment at the organization's scope. Every permission check, scope filter and RLS policy then applies as for an auditor. Ending the session needs `role_assignment:delete` in the organization (org admins), or being the admin who opened it. Tests: `tests/integration/test_hardening.py`, `tests/security/test_cross_tenant_api.py::test_hardening_endpoints_are_isolated`.

## 5. Separation of duties (approvals)

| Rule | Enforcement |
|---|---|
| An agent can never approve anything | No agent principal can hold `approve`; the decision endpoint rejects non-user principals; a DB trigger rejects decisions without a human `decided_by_user_id` |
| Requester ≠ approver | API check + DB trigger |
| For agent-proposed requests, the human who **initiated** the agent run ≠ approver for `HIGH`/`CRITICAL` risk | API check + DB trigger on `initiating_user_id` |
| Two distinct approvers when `required_approvals = 2` | `UNIQUE (approval_request_id, decided_by_user_id)`; status moves to `APPROVED` only when the count of approvals is reached |
| Approver must hold `<action_type>:approve` at a scope covering the request's `scope_path` at **decision time** | Engine re-evaluates on decision |
| Expired requests cannot be approved | `expires_at` checked inside the decision transaction (`SELECT … FOR UPDATE`); timer function marks `EXPIRED` |
| Executed exactly once | Executor uses the request's `idempotency_key`; state transition `APPROVED → EXECUTED` is conditional (`WHERE status='APPROVED'`) |

Approval state machine:

```mermaid
stateDiagram-v2
  [*] --> PENDING: submitted (user or agent)
  PENDING --> APPROVED: required approvals reached
  PENDING --> REJECTED: any reject
  PENDING --> EXPIRED: expires_at passed
  PENDING --> CANCELLED: requester cancels
  APPROVED --> EXECUTED: executor success
  APPROVED --> EXECUTION_FAILED: executor gave up after retries
  EXECUTION_FAILED --> APPROVED: manual retry (audited)
  REJECTED --> [*]
  EXPIRED --> [*]
  EXECUTED --> [*]
  CANCELLED --> [*]
```

Default expiry: shutdown 1 h, schedule change 8 h, work order 24 h, purchase / inventory 72 h (configurable per org).

## 6. Security test plan (automated, M1 onward)

The test suite generates **two organizations** with identical structure and a user for every role in each. It then runs these suites:

| Suite | Assertion |
|---|---|
| Cross-tenant read | For every list/detail endpoint and every MCP tool: org B user gets 404 (not 403, to avoid leaking existence) for org A ids; lists never contain org A rows |
| Cross-tenant write | Creating or updating with a foreign parent id fails (API 404; DB composite FK rejects even if the API check is bypassed) |
| RLS direct | As `fp_app` with no `app.org_id`, `SELECT` returns 0 rows on every tenant table; with org B context, org A rows are invisible and inserts with org A id fail `WITH CHECK` |
| Matrix conformance | Parameterised from the matrix above (stored as `permissions.yaml`, the single source used for seeding): every role × resource × action combination is checked for allow/deny |
| Scope | A factory-scoped Plant Manager cannot see or act on another factory in the same org |
| Privilege escalation | Org Admin cannot grant `platform_admin`; a user cannot change their own assignments; mass-assignment of `organization_id`, `is_platform_admin`, `status` fields is ignored or rejected |
| SoD | Requester self-approval, initiator approval of a high-risk agent proposal, double approval by one user and approval after expiry all fail |
| Agent | An agent run initiated by a Data Analyst cannot call proposal tools; an agent principal cannot call the decision endpoint; prompt-injected tool output cannot widen tool access |
| Token | Expired, wrong audience, wrong issuer and `alg=none` tokens are all rejected |
