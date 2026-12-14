# Threat model

**Audience:** reviewers of FactoryPulse AI's security: engineers changing the code, and anyone assessing the design.
**Method:** STRIDE per trust boundary, against the system as built at Milestone 9 (docs 01–07). Each threat names the
control that addresses it and where that control is tested. Residual risks are listed at the end.
**Companion:** [OWASP ASVS L2 checklist](asvs-l2.md); [break-glass runbook](../runbooks/break-glass.md).

## 1. What we protect

| Asset | Why it matters |
|---|---|
| Tenant operational data (machines, telemetry, incidents, orders, suppliers, inventory) | Confidential to each customer; one customer must never see another's |
| Actions with physical effect (machine shutdown, work orders, schedule changes, purchases, inventory adjustments) | A forged or unapproved action can stop a line or move money |
| The audit trail | Evidence of who did what; must be complete and tamper-evident |
| Identities and grants (users, role assignments, platform admin flag) | Control everything above |
| LLM budget and model access | Cost; a prompt can also try to subvert the agents |
| Credentials | There are almost none by design: managed identities and Entra tokens (doc 07 §4) |

## 2. Actors

* **Tenant users:** each holds roles at scopes (organization, factory, line; doc 03). Assumed authenticated by Entra
  ID, but possibly malicious or compromised within their grants.
* **Platform administrators:** manage organizations. They have no tenant data access except through break-glass.
* **Agents:** LLM-driven runs that act with the permissions of the user or incident that started them, intersected
  with the agent's own allow-list (doc 06). Their inputs include text from telemetry, documents and users, which
  may carry prompt injection.
* **Integrations:** the ERP service principal, gateways sending telemetry.
* **External attackers:** unauthenticated, on the internet, against the web, API and MCP endpoints.

## 3. Trust boundaries and data flows

```
Browser ──HTTPS──▶ web (nginx: static + /api proxy) ──▶ api (FastAPI) ──▶ Postgres (RLS)
MCP client ─HTTPS─▶ mcp (Entra OAuth) ──────────────────────────────────▶ Postgres (RLS)
Gateway ──AMQP/MQTT─▶ Event Hubs / IoT Hub ─▶ stream-processor ─▶ Postgres / ADX
api, workers ──outbox──▶ bus (Postgres queue or Service Bus) ──▶ correlator, agent, executor, notifications
agent ──HTTPS──▶ model endpoint (Azure OpenAI / GitHub Models) + Content Safety
```

B1 internet → web/API/MCP · B2 API → database · B3 service → bus → consumer · B4 agent → model and tools ·
B5 tenant ↔ tenant (inside every table) · B6 platform ↔ tenant · B7 CI/CD → Azure.

## 4. Threats and controls

### Spoofing

| # | Threat | Control | Verified by |
|---|---|---|---|
| S1 | Forged or replayed bearer token | RS256 only (header `alg` checked before decode); issuer, audience, `exp`, `iat`, `oid` required; 30 s leeway; Entra JWKS in production | `tests/unit/test_tokens.py` |
| S2 | Development sign-in left on in production | Settings refuse `dev_auth_enabled` in staging and production, and `auth_mode=entra` requires it off; the dev token endpoint is not mounted otherwise | `core/config.py` validators; deploy smoke test (`/api/v1/me` → 401) |
| S3 | A disabled user keeps working with a valid token | The principal is reloaded per request; disabled users are refused (`load_principal`) | `test_escalation_and_scope.py` |
| S4 | Forged bus message (a fake `action.execute`) | Only workloads hold sender rights (Service Bus RBAC per entity; locally the `fp_worker` role); the executor re-reads the approval and refuses unless it is APPROVED and unexecuted | `test_approvals_sod.py`, `test_agent_security.py` |
| S5 | Someone impersonates a platform admin inside a tenant | Break-glass header accepted only from the admin who opened that session, while it is open; every request is audited in the tenant's chain | `test_hardening.py` |

### Tampering

| # | Threat | Control | Verified by |
|---|---|---|---|
| T1 | SQL injection | All SQL uses bound parameters; the 24 `noqa: S608` sites only join fixed fragments (reviewed) | ruff `S` rules in CI and `security.yml` |
| T2 | Mass assignment, unexpected fields | Pydantic models with `extra="forbid"` on every write body | API tests (422) |
| T3 | Lost update or double execution | ETag/If-Match on decisions and updates; Idempotency-Key on run starts and decisions; unique keys and `processed_messages` in consumers | `test_approvals_sod.py::test_decision_endpoint_requires_preconditions` |
| T4 | Audit log edited or deleted | Hash chain per organization computed in the database; `fp_app` has INSERT only; verification endpoint | `test_identity_api.py` (verify), audit page |
| T5 | A replayed dead letter causes harm | Replay requires `system_monitoring:execute`, is audited, and is refused for `action-execution` (retry goes through the approval, which re-checks it); handlers are idempotent | `test_hardening.py::test_dead_letter_triage` |
| T6 | Prompt injection makes an agent take an action | Agents cannot act: high-risk tools only *propose*, and a human with the approve permission, who is not the requester or initiator, decides (separation of duties). Content Safety Prompt Shields screen untrusted text | `test_agent_security.py`, eval cases |

### Repudiation

| # | Threat | Control |
|---|---|---|
| R1 | A user denies a decision or change | Every write records actor, request id and trace id in the audit chain inside the same transaction |
| R2 | Denied attempts leave no trace | Authorization denials are audited in a separate transaction, so they survive the request's rollback, and counted (`fp.api.authz_denied`, alert `authz-denied`) |
| R3 | Platform access to tenant data is deniable | Break-glass start and end are recorded in both chains; each request under a session in the tenant's; the tenant is notified |

### Information disclosure

| # | Threat | Control | Verified by |
|---|---|---|---|
| I1 | Cross-tenant read (IDOR, missing filter) | Postgres RLS with `FORCE` on every table with `organization_id`; the app sets tenant context per transaction; foreign ids return 404, not 403 | `tests/security/test_rls.py` (every tenant table, enforced by a catalogue query), `test_cross_tenant_api.py` |
| I2 | Within-tenant over-read (a technician reading another factory) | ltree scope checks in `require()` and list filters | `test_escalation_and_scope.py`, `test_matrix_conformance.py` |
| I3 | Secrets in code or images | No client secrets: managed identities, OIDC to GitHub; gitleaks on full history; Trivy secret scan on images | `security.yml`, `build.yml` |
| I4 | Sensitive data in logs and traces | Structured logs without prompt text or PII by default; agent step text stored in the tenant's rows, not in logs | Code review; doc 07 §5 |
| I5 | Clickjacking, content sniffing, mixed content | CSP with `frame-ancestors 'none'`, X-Frame-Options, nosniff, HSTS, Referrer-Policy, Permissions-Policy on **every** response (an nginx bug that dropped them from the app shell was fixed in M9) | e2e header check (`frontend/e2e/hardening.spec.ts`) |
| I6 | Dead-letter payloads leak across tenants | Dead-letter functions filter by `app_current_org()` | `test_cross_tenant_api.py::test_hardening_endpoints_are_isolated` |

### Denial of service

| # | Threat | Control | Verified by |
|---|---|---|---|
| D1 | Request floods | Token buckets per client IP (before auth), per user (reads and writes separately) and per organization; 429 with Retry-After; probes exempt | `test_hardening.py::test_per_user_limit_returns_429_with_retry_after` |
| D2 | LLM cost exhaustion | 2 agent runs per user per minute (counted in the database, so it holds across replicas); per-organization runs per hour and tokens per day; MCP tool calls limited per user | `test_hardening.py::test_agent_runs_are_limited_per_user_per_minute`, budget tests |
| D3 | Poison message blocks a queue | Bounded retries, then DEAD; per-key ordering only; DLQ triage UI and alerts | `test_event_bus.py` |
| D4 | Large bodies | nginx default body limit (1 MB); Pydantic field length limits | |

### Elevation of privilege

| # | Threat | Control | Verified by |
|---|---|---|---|
| E1 | Granting yourself a role or a wider scope | Role assignment needs `role_assignment:create` at a scope that covers the target; `platform_admin` is not assignable; no self-escalation | `test_escalation_and_scope.py` |
| E2 | Approving your own request | The requester and the initiating user of the agent run cannot decide; enforced in the service *and* by database constraints | `test_approvals_sod.py` |
| E3 | Agent exceeds the user's rights | Agent principal = user grants ∩ agent allow-list, re-evaluated per run; MCP tools use the same `require()` as REST | `test_mcp_parity.py`, `test_agent_security.py` |
| E4 | Break-glass used to write | The session principal is built with only the Auditor role and `is_platform_admin=False` | `test_hardening.py` |
| E5 | CI/CD pipeline compromise | OIDC federated credentials scoped to an environment; deploy is manual and gated on a repository variable; actions pinned to major versions, CodeQL scans workflow files (`actions` language) | `security.yml` |

## 5. Residual risks and decisions

| Risk | Why accepted (or the plan) |
|---|---|
| Rate-limit buckets are per API replica (in memory) | With *n* replicas a client can get up to *n* × the limit. The agent-run limit is exact (database). Front Door WAF rate rules are the production option (doc 07 §6), not deployed under ADR-0007 |
| `orjson` 3.13.0 advisories (no fixed release) | Only reachable via LangSmith trace upload and LangGraph's remote client, neither used. Ignored by ID in `security.yml`, to be removed once a fix ships |
| CSP allows `style-src 'unsafe-inline'` | React inline styles; no `unsafe-inline` for scripts. Revisit with nonce-based styles if user-supplied HTML is ever rendered (it is not) |
| Every request under break-glass is audited, which adds an audit row per page load | Intended: the customer sees exactly what was viewed |
| The SSE stream does not honour break-glass | The live stream stays off while acting under break-glass; pages show data as of each request. Accepted for an emergency, read-only tool |
| Prompt Shields are not available locally | The local stack uses the playbook model (no LLM); Content Safety runs in tiers B/C only |
| No WAF or DDoS protection beyond Azure's platform defaults | Zero-cost constraint (ADR-0007). Front Door Standard + WAF is the documented upgrade |
