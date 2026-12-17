# FactoryPulse AI

A multi-tenant manufacturing intelligence and operations platform on Microsoft Azure. It ingests industrial telemetry in real time and detects anomalies with deterministic stream processing. Supervisor-based AI agents then investigate incidents and propose recovery actions, which only take effect after human approval.

> **Status: Milestone 10 (performance, local) complete** ([M10 validation](docs/validation/M10.md) · [Benchmarks](docs/benchmarks.md) · [M9](docs/validation/M9.md) · [Threat model](docs/security/threat-model.md) · [ASVS L2](docs/security/asvs-l2.md) · [M8](docs/validation/M8.md) · [M7](docs/validation/M7.md) · [M6](docs/validation/M6.md) · [Agent Evaluation Report](docs/evaluation/agent-evaluation-report.md) · [M5](docs/validation/M5.md) · [M4](docs/validation/M4.md) · [M3](docs/validation/M3.md) · [M2](docs/validation/M2.md) · [M1](docs/validation/M1.md)). Built as a zero-cost portfolio project: it runs fully locally, and the Azure reference architecture is written in Terraform and validated in CI ([ADR-0007](docs/adr/0007-zero-cost-delivery.md)). See the [delivery plan](docs/architecture/08-milestones.md).

## Design package

| Doc | Contents |
|---|---|
| [01 System architecture](docs/architecture/01-system-architecture.md) | Context and container diagrams, escalation funnel, key flows, local dev topology, deviations from spec |
| [02 Data model](docs/architecture/02-data-model.md) | ER diagrams, constraints, RLS design, indexes, sample queries, ADX schema |
| [03 RBAC](docs/architecture/03-rbac.md) | Roles, permission matrix, agent principals, separation of duties, security test plan |
| [04 Event schemas](docs/architecture/04-event-schemas.md) | CloudEvents envelope, telemetry schema, partitioning, Service Bus topology, dedup/replay, detectors |
| [05 API spec](docs/architecture/05-api-spec.md) | REST conventions and endpoint catalog |
| [06 Agent design](docs/architecture/06-agent-design.md) | Supervisor + 4 specialists, tool gateway, limits, prompt-injection controls, RAG, evaluation |
| [07 Azure infrastructure](docs/architecture/07-azure-infrastructure.md) | Environments, resources and SKUs, network, managed identities, observability, CI/CD, cost model |
| [08 Milestones](docs/architecture/08-milestones.md) | Repo layout, simulator design, M0–M11 plan, open questions |
| [ADRs](docs/adr/) | Key decisions and their trade-offs |

## Architecture at a glance

```
Simulator ─► IoT Hub ─► Event Hubs ─┬─► ADX (time series) ◄── API queries
            (gateway path) ─────────┤
                                    ├─► Capture ─► ADLS Gen2 (history)
                                    └─► stream-processor ─► anomalies ─► Service Bus
                                                                          │
         React UI ◄─► FastAPI ◄─► PostgreSQL (RLS) ◄── incident-correlator ◄┘
                         ▲                                │
                MCP server│        agent-worker (orchestrator → 4 specialist child runs)
                         │                                │ proposes
                         └── approvals (human) ─► action-executor
```

## First demo (M3)

Overheating → incident → AI agent investigates and proposes a work order → a Maintenance Manager approves → the work order exists → every step is in the tamper-evident audit trail. No LLM account needed: the agent runs on the offline **playbook** model by default (set `FP_LLM_PROVIDER=github` or `ollama` in `.env` to use a real model).

```bash
docker compose up -d --build   # Postgres, API, streaming workers, agent worker, action executor, web app on :8080
make seed                      # first run only: two demo tenants
make demo                      # raise a fresh overheating incident on the demo line (about 2 s)
```

Open <http://localhost:8080>, sign in as **Maintenance Manager (Acme Precision Manufacturing)** and open **Approvals**: the agent's proposal is waiting, with its findings, the evidence it cites and its full tool trace. Approve it and follow the link to the new work order. `make e2e` runs the same flow as a Playwright test.

## Quick start

Requirements: Docker, [uv](https://docs.astral.sh/uv/), make; Node.js 22+ for the web app.

```bash
make up          # start Postgres, apply migrations, seed demo tenants, run the API on :8000
make test        # 455 tests: unit, integration, security (cross-tenant, RLS, RBAC matrix, SoD, agents, MCP), streaming e2e
make web         # web app with hot reload on :5173 (proxies the API on :8000)
make check       # lint + strict type check + tests + web checks (what CI runs, except e2e)
make help        # all commands
```

Then open the interactive API docs at <http://localhost:8000/api/v1/docs>. To call the API as a demo user (one per role per organization):

```bash
curl -s localhost:8000/api/v1/dev-auth/users | jq '.[] | {org, role, email}'
TOKEN=$(curl -s -X POST localhost:8000/api/v1/dev-auth/token -H 'content-type: application/json' \
  -d "$(curl -s localhost:8000/api/v1/dev-auth/users | jq -c '.[] | select(.role=="plant_manager") | {oid, email}' | head -1)" \
  | jq -r .access_token)
curl -s "localhost:8000/api/v1/machines?limit=5" -H "Authorization: Bearer $TOKEN" | jq
```

The dev token issuer exists only for local use; settings refuse to enable it in staging or production, where Entra ID is the issuer.

### Streaming: telemetry → anomalies → incidents

```bash
make streaming   # Event Hubs emulator + Azurite (ready after ~20 s)
make workers     # terminal 1: stream processor, time-series sink, incident correlator
make smoke       # terminal 2: 3 minutes of live telemetry for 120 machines with two faults and a plant outage
```

Then, as a demo user: `GET /api/v1/incidents`, `GET /api/v1/machine-states?state=FAULT`, `GET /api/v1/machines/{id}/telemetry?sensor_type=TEMPERATURE&bin_seconds=10`. Other ways to drive it:

```bash
make sim SCENARIO=mixed DURATION=3600              # real-time scenario (healthy, overheating, gradual_degradation,
                                                   #   abnormal_vibration, sudden_failure, factory_downtime, mixed)
cd backend && uv run fp-sim evaluate --synthetic --scenario mixed --duration 6600 --seeds 1 2 3   # detector precision/recall
docker compose up -d --build                       # everything in containers, workers included
```

Detection on synthetic ground truth: 150/150 injected faults found with 0 false positives over 35 seeded runs. Live latency from telemetry enqueue to anomaly is about 40 ms (p50). See [M2 validation](docs/validation/M2.md) for the method and its caveats.

### Tracing: one trace from reading to execution

`docker compose up -d` also starts the .NET Aspire dashboard. Open <http://localhost:18888>, run `make demo`, and the trace (simulator → stream processor → correlator → agent run with each model call and tool call; after approval, the executor) appears under **Traces**; `fp-demo` prints its `trace_id`. Processes started on the host (`make workers`, `uv run …`) export to it when `FP_OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:18890` is set. See [M4 validation](docs/validation/M4.md).

### Operations domains: production, quality, supply chain (M5)

The seed now includes suppliers, inventory with material lots, purchase orders, production orders with batches, and inspections with defects. An ERP/MES feed (`POST /api/v1/integrations/erp/events`, service identity only) drives business rules in the correlator, which open QUALITY incidents (a defect spike, naming the lot and its supplier) and SUPPLY incidents (stock-out risk). All five approval types now run end to end: maintenance work order, machine shutdown, schedule change, purchase request (per-role amount limits, a second approver above the requester's limit) and inventory adjustment (a Plant Manager above the value limit).

```bash
make reseed                                                     # fresh data (the scenarios change stock and suppliers)
cd backend && uv run fp-sim business --scenario business_mixed  # in process: recall, precision, delay per domain
uv run fp-sim business --scenario supplier_disruption --transport http   # through the running stack's API
```

Then open http://localhost:8080 → **Incidents**. See [M5 validation](docs/validation/M5.md).

### Multi-agent investigations, MCP and evaluation (M6)

Every HIGH or CRITICAL incident now goes to an **Operations Orchestrator**. It hands off to the Predictive Maintenance, Quality Assurance, Supply Chain or Production Intelligence specialist that the incident calls for, and assembles a recovery plan. Each handoff is a child run with its own least-privilege principal and trace. Specialists propose actions (work orders, shutdowns, purchase and schedule requests); people approve them. Untrusted text (notes, supplier messages, knowledge documents, questions) is screened by a prompt shield and quarantined when flagged.

```bash
cd backend
uv run fp-sim business --scenario business_mixed --transport http   # QUALITY and SUPPLY incidents → orchestrator runs
uv run fp-eval --suite smoke    # 11 evaluation cases (~20 s); --suite all runs 80 (~2.5 min)
```

Open an incident's agent run in the web app to see the recovery plan, the specialists consulted and every tool call. The **MCP server** (`docker compose` service `mcp-server`, <http://localhost:8001/mcp>) exposes 12 read-only tools to external agents, with the same permissions, tenant isolation and audit as the API ([doc 05 §2.9](docs/architecture/05-api-spec.md)). The [Agent Evaluation Report](docs/evaluation/agent-evaluation-report.md) has the gates and what they do and do not show.

### Dashboards and digital twin (M7)

Sign in as any role and the web app opens on the **Executive dashboard** (OEE, output against target, downtime, incidents, fleet health, stock-out risk, defects, approvals and agent activity, for every factory in the role's scope). From there: **Factory overview**, **Production lines** (OEE trend by hour, shift or day; machine health; orders), **Predictive maintenance**, **Quality** (Pareto by code, machine, lot or supplier), **Supply chain**, **Inventory**, and the **Digital twin**: every line as a lane of machines in process order, FEEDS and DEPENDS_ON links, live state, and a DTDL v3 export. Each page reads the real API, and each role sees only the pages and rows it may read. `make reseed` adds 14 days of synthetic production history (`--history-days`), so trends are populated before any live production; `make sim` adds live machine state.

```bash
make reseed && make sim DURATION=600   # then open http://localhost:8080
curl -s -H "Authorization: Bearer $TOKEN" "localhost:8000/api/v1/twin/export?format=dtdl" | jq '.models | length'
```

See [M7 validation](docs/validation/M7.md).

### Administration (M8)

The **Administration** menu appears for roles that may use it. **Users**: invite a user by Entra object id, enable or disable an account, grant and remove scoped roles (the API refuses escalation). **Roles and permissions**: the role × resource matrix from the permission catalog. **Audit log**: filter by action (exact or `prefix.*`), outcome, resource and date, open an event's details, and **verify the hash chain**. **Technicians**: shift, skills and availability (maintenance managers). **Simulator**: queue a scenario for a factory, watch its progress and stop it; the `sim-runner` worker streams it in real time through the normal pipeline, one run per organization at a time. **System monitoring**: worker heartbeats, queue depth and dead letters, telemetry freshness, agent failure rate, and hourly activity for the organization.

```bash
docker compose up -d                     # includes sim-runner; sign in as Org Admin → Administration → Simulator
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"scenario":"overheating","duration_s":900,"line_limit":1}' localhost:8000/api/v1/simulator/runs
curl -s -H "Authorization: Bearer $TOKEN" localhost:8000/api/v1/system/health | jq .status
```

See [M8 validation](docs/validation/M8.md).

### Hardening and observability (M9)

- **Notifications**: a bell in the top bar for approvals to decide, decisions and executions on your requests, HIGH/CRITICAL incidents in your scope, and break-glass sessions opened into your organization. In-app only, written by the `notifications` consumer.
- **AI usage**: tokens, cost, runs, failures and budget meters per agent, model and day (`GET /agent-runs/usage`).
- **Dead-letter triage**: System monitoring lists dead-lettered messages; org admins inspect, replay or discard them (audited).
- **Rate limiting**: per IP, user (read and write) and organization, with `429` and `Retry-After`; agent runs are limited per minute in the database.
- **Break-glass**: a platform admin opens a time-boxed, read-only, audited session into one customer organization; the tenant sees it and can end it. See the [runbook](docs/runbooks/break-glass.md).
- **Production schedule adherence**: a PRODUCTION incident when a line falls behind its order plan, with a relief-line recommendation from the agents.
- **Security**: `security.yml` runs CodeQL, pip-audit, npm audit, gitleaks, Trivy and ruff security rules. The web image runs nginx as a non-root user and sends security headers. See the [threat model](docs/security/threat-model.md) and the [OWASP ASVS L2 review](docs/security/asvs-l2.md).
- **Azure observability (validated, not deployed)**: three App Insights workbooks (streaming, agent tokens and cost, API and security) and alerts for break-glass, agent budget, rate limiting, authorization denials, DLQ depth and Postgres CPU.

```bash
curl -s -H "Authorization: Bearer $TOKEN" "localhost:8000/api/v1/notifications?unread=true" | jq .unread
curl -s -H "Authorization: Bearer $TOKEN" "localhost:8000/api/v1/agent-runs/usage?days=7" | jq .totals
curl -s -H "Authorization: Bearer $TOKEN" localhost:8000/api/v1/system/dead-letters | jq length
```

See [M9 validation](docs/validation/M9.md).

### Performance (M10, local)

Measured on one laptop (Apple M4 Pro, Docker Desktop) against the **large** profile: 5,000 machines, 25,000 sensors and **51 million** backfilled readings. All numbers, methods and caveats are in [docs/benchmarks.md](docs/benchmarks.md).

| | Result |
|---|---|
| History backfill | 51M readings in 19 min 45 s (43,000 readings/s, `fp-sim backfill`) |
| Consumer capacity (target 5,000 msg/s) | stream-processor **13,600 msg/s** on one process; ts-sink 6,400 (one) / 8,200 (two replicas) |
| End to end through the Event Hubs emulator | 2,500 msg/s sustained (the emulator's ~1 MB/s cap); lag p50 ≈ 2 s, flat |
| Detection | 9 of 9 injected faults, 0 false positives; the platform adds ≈ 1 s (p95 1.3 s) |
| Sudden failure → shutdown proposal | under 4 s: detected in 2.4–2.7 s, agent proposal p50 0.94 s (scripted model, no LLM latency) |
| API, 100 concurrent users (Locust) | 14,806 requests, 0 failures; p50 15 ms, p95 170 ms, p99 360 ms |
| Time-series queries (148M readings) | machine chart over 1 h: 0.8 ms cached, 17 ms from disk; System monitoring 24 h: 0.94 ms |

M10 fixed what the large profile exposed: two plan-level hot spots (System monitoring 130 s → 8 ms, organization dashboard 2.1 s → 0.11 s), a WAL-bound second B-tree on `ts_readings`, a deadlock in the new ingest counters, and false throughput drops from lagging gateways.

```bash
make bench-db && make bench-up    # build the benchmark database (~20 min) and point the stack at it
make bench-queries                # time-series query benchmark
ACTIVE=3 make bench-load          # end-to-end ingestion, detection and agent latency
make bench-locust                 # 100 concurrent API users
make bench-down                   # back to the demo database
```

### Infrastructure (validated, not deployed)

```bash
make infra-check   # terraform fmt + validate (every root), tflint, Checkov; all in Docker, no Azure account needed
```

`infra/` holds the full Azure reference architecture (tier C: `envs/dev|staging|prod`) and a free-tier configuration (tier B: `envs/free`), with a bootstrap root for state and GitHub OIDC. Nothing is applied by default; [doc 07 §10](docs/architecture/07-azure-infrastructure.md) is the optional free-tier runbook and `deploy.yml` only runs when the repository enables it.

## Repository layout

```
backend/            FastAPI service, domain logic, authorization, streaming workers, agents, action executor,
                    simulator, migrations, tests
frontend/           React web app (Vite, TypeScript, TanStack Query) and Playwright end-to-end tests
contracts/          REST contract: OpenAPI 3.1 (generated: `fp-openapi`; the web app's types come from it)
deploy/local/       Local-only bootstrap: Postgres roles, Event Hubs emulator config, simulator scenarios
schemas/            Event contracts as JSON Schema (generated: `fp-schemas export`)
docs/architecture/  Design package (01–08)
docs/adr/           Architecture decision records
docs/validation/    Per-milestone validation records
docs/evaluation/    Agent Evaluation Report (results in backend/evals/results/)
.github/workflows/  ci (tests, Kustainer, e2e), evals (agent evaluation), infra (Terraform checks), build (images),
                    deploy (manual, off by default)
infra/              Terraform: bootstrap, modules, envs/dev|staging|prod (tier C), envs/free (tier B), scripts
```
