# FactoryPulse AI

[![ci](https://github.com/christobobby25/factorypulse-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/christobobby25/factorypulse-ai/actions/workflows/ci.yml)
[![security](https://github.com/christobobby25/factorypulse-ai/actions/workflows/security.yml/badge.svg)](https://github.com/christobobby25/factorypulse-ai/actions/workflows/security.yml)
[![infra](https://github.com/christobobby25/factorypulse-ai/actions/workflows/infra.yml/badge.svg)](https://github.com/christobobby25/factorypulse-ai/actions/workflows/infra.yml)

A multi-tenant manufacturing intelligence platform for Microsoft Azure. It ingests machine telemetry in real time
and finds faults with deterministic stream processing. AI agents then investigate the incidents and propose recovery
actions, which only take effect after a person approves them, and every step is written to a tamper-evident audit trail.

**▶ [Watch the 3½-minute walkthrough](docs/media/walkthrough.mp4)** · [Demo script](docs/demo-script.md) ·
[Architecture](docs/architecture/01-system-architecture.md) · [Benchmarks](docs/benchmarks.md) ·
[Threat model](docs/security/threat-model.md)

![The agent's investigation of an overheating incident: findings with cited evidence, the specialist it consulted, the proposed action and the full tool trace](docs/images/04-agent-run.png)

It runs entirely on a laptop with Docker, with no cloud account and no LLM key. The Azure deployment is written in
Terraform and validated in CI but never applied: this is a zero-cost portfolio project
([ADR-0007](docs/adr/0007-zero-cost-delivery.md)).

## What it shows

- **Deterministic before generative.** 5,000 readings a second become a few incidents an hour through windowed
  detectors (threshold, rate of change, rolling z-score, EWMA drift, state codes) and incident correlation. An LLM is
  only called for an incident, within a per-organization budget ([doc 01 §4](docs/architecture/01-system-architecture.md#4-the-escalation-funnel-why-llms-are-not-called-per-reading)).
- **Agents propose, people approve, services execute.** An orchestrator hands off to maintenance, quality, supply
  chain and production specialists. They call typed tools, cite the evidence they used, and can only *propose*
  actions. No agent identity holds an approve permission, separation of duties is enforced in both the API and the
  database, and purchases have per-role amount limits ([doc 06](docs/architecture/06-agent-design.md)).
- **Tenant isolation in two layers.** API authorization plus Postgres row-level security, with a security suite
  that checks every endpoint and MCP tool for cross-tenant access, escalation and RBAC conformance
  ([doc 03](docs/architecture/03-rbac.md), [ADR-0004](docs/adr/0004-tenancy-and-rls.md)).
- **Production engineering.** Outbox and idempotent consumers, dead-letter triage with replay, OpenTelemetry from
  the sensor reading to the executed action, rate limiting, a hash-chained audit log, audited break-glass access,
  a STRIDE threat model and an OWASP ASVS L2 review.
- **Measured.** 13,600 msg/s through one detection process, 12 of 12 injected faults found with no false positives,
  and 100 concurrent API users at p95 170 ms, all on one laptop ([benchmarks](docs/benchmarks.md)). The agents pass
  every evaluation gate over 80 cases, with zero unauthorized tool calls ([evaluation report](docs/evaluation/agent-evaluation-report.md)).

| Executive dashboard | Digital twin |
|---|---|
| ![Executive dashboard: OEE, output, downtime and risk across factories](docs/images/02-executive-dashboard.png) | ![Digital twin: each line as a lane of machines with process flow and live state](docs/images/03-digital-twin.png) |
| **Approval with evidence** | **Hash-chained audit log** |
| ![An agent's proposed work order waiting for a human decision, with the evidence it cites](docs/images/05-approval.png) | ![Audit log with the hash chain verified intact](docs/images/06-audit-log.png) |

## Architecture

```mermaid
flowchart LR
  SIM[Simulator<br/>or factory gateway] -->|telemetry| EH[(Event Hubs)]
  EH --> SP[stream-processor<br/>dedup · windows · detectors]
  EH --> TS[(Time series<br/>ADX · Postgres locally)]
  SP -->|anomalies| BUS[(Service Bus<br/>Postgres queue locally)]
  BUS --> COR[incident-correlator<br/>incidents · business rules · rollups]
  COR -->|agent tasks| BUS
  BUS --> AG[agent-worker<br/>orchestrator + 4 specialists]
  AG -->|typed tools| DOM[Domain services]
  AG -.->|proposals| PG
  WEB[React web app] --> API[FastAPI]
  MCP[MCP server<br/>12 read-only tools] --> DOM
  API --> DOM --> PG[(PostgreSQL<br/>row-level security)]
  API -->|approved actions| BUS
  BUS --> EXE[action-executor<br/>idempotent]
  EXE --> PG
  API --> TS
```

Every service is one Python package (`factorypulse`) with separate entrypoints, so the API, the MCP server and the
agents share one authorization engine and one set of domain services. Locally, each Azure service is replaced by an
emulator or an adapter with the same contract (doc 01 §8): the Event Hubs emulator, a Postgres-backed bus, a Postgres
time-series store, a dev OIDC issuer and an offline *playbook* model. In Azure: Container Apps, Event Hubs, Service
Bus, Azure Data Explorer, PostgreSQL Flexible Server, AI Search, Azure OpenAI and Entra ID
([doc 07](docs/architecture/07-azure-infrastructure.md)).

## Run it

Requirements: Docker, [uv](https://docs.astral.sh/uv/) and make; Node.js 22+ for web development and the e2e tests.

```bash
docker compose up -d --build   # Postgres, emulators, API, workers, agents, executor; web app on :8080
make stack-seed                # first run only: two demo organizations, one identity per role
make demo                      # raise a fresh overheating incident on the demo line (about 2 s)
```

Open <http://localhost:8080>, sign in as **Maintenance Manager (Acme Precision Manufacturing)** and open
**Approvals**. The agent's proposal is waiting there, with its findings, the evidence it cites and its tool trace. Approve
it, then follow the link to the work order. The [demo script](docs/demo-script.md) is the full tour, and
`make walkthrough` records it.

| Also running | Where |
|---|---|
| Interactive API docs | <http://localhost:8000/api/v1/docs> |
| Traces (Aspire dashboard): reading → detection → agent → approval → execution | <http://localhost:18888> |
| MCP server for external AI clients | <http://localhost:8001/mcp> |

To use a real model instead of the offline playbook, set `FP_LLM_PROVIDER=github` (GitHub Models, free) or `ollama`
in `.env`. Tests never call a live model.

### Calling the API

The dev token issuer gives a token for any demo identity. It refuses to run in staging or production, where
Entra ID is the issuer.

```bash
curl -s localhost:8000/api/v1/dev-auth/users | jq '.[] | {org, role, email}'
TOKEN=$(curl -s -X POST localhost:8000/api/v1/dev-auth/token -H 'content-type: application/json' \
  -d "$(curl -s localhost:8000/api/v1/dev-auth/users | jq -c '.[] | select(.role=="plant_manager") | {oid, email}' | head -1)" \
  | jq -r .access_token)
curl -s "localhost:8000/api/v1/machines?limit=5" -H "Authorization: Bearer $TOKEN" | jq
```

## Tour of the platform

| Area | What to try |
|---|---|
| **Streaming and detection** | Live telemetry: **Administration → Simulator** (Org Admin), or `make sim SCENARIO=mixed`. Scenarios: `overheating`, `gradual_degradation`, `abnormal_vibration`, `sudden_failure`, `factory_downtime`, `mixed`. Detector precision and recall on synthetic ground truth: `cd backend && uv run fp-sim evaluate --synthetic --scenario mixed --duration 6600 --seeds 1 2 3` |
| **Operations domains** | Production orders and OEE, quality inspections and defects, suppliers, purchase orders and inventory. An ERP/MES feed (`POST /integrations/erp/events`) drives business rules that open QUALITY, SUPPLY and PRODUCTION incidents: `cd backend && uv run fp-sim business --scenario business_mixed --transport http` |
| **Agents and approvals** | Five approval types: work order, machine shutdown, schedule change, purchase request (amount limits, second approver), inventory adjustment. Agent evaluation: `cd backend && uv run fp-eval --suite smoke` (11 cases, about 20 s; `--suite all` runs 80) |
| **Dashboards** | Executive dashboard, factory overview, production lines, machine monitoring (live over SSE), predictive maintenance, quality Pareto, supply chain, inventory, digital twin with DTDL export (`GET /twin/export?format=dtdl`) |
| **Administration** | Users and scoped role grants, the permission matrix, audit log with hash-chain verification, technicians, simulator control, system monitoring, dead-letter replay, AI usage and budgets |
| **Security** | Rate limiting, notifications, break-glass access ([runbook](docs/runbooks/break-glass.md)), security headers, non-root images. CI runs CodeQL, pip-audit, npm audit, gitleaks, Trivy and ruff security rules |

## Results

| | |
|---|---|
| Tests | 550 backend tests (unit, integration, the security suite of 265, streaming e2e, migration up/down), web unit tests, 19 Playwright e2e tests: `make check`, `make e2e` |
| Detection | 150/150 synthetic faults with 0 false positives over 35 seeded runs; under load, 12 of 12 with the platform adding about 1 s ([M2](docs/validation/M2.md), [benchmarks §5](docs/benchmarks.md)) |
| Agents | All gates met over 80 cases: correct root cause in the top 2 and correct action in 100 %, 0 unauthorized tool calls, 0 cross-tenant references ([report](docs/evaluation/agent-evaluation-report.md)). Measured with the deterministic playbook model; a real model will score lower, and the same harness measures it |
| Throughput | Stream processor 13,600 msg/s on one process (target 5,000); 2,500 msg/s end to end, which is the local Event Hubs emulator's limit; 51M readings backfilled in under 20 minutes |
| API | 100 concurrent users: 14,806 requests, 0 failures, p50 15 ms, p95 170 ms |
| Infrastructure | `terraform validate`, tflint and Checkov (221 passed, 0 failed) on every environment: `make infra-check` |

What these numbers do not show is written next to each of them: the [benchmark limits](docs/benchmarks.md) (one laptop,
emulators, no Azure) and the [evaluation caveats](docs/evaluation/agent-evaluation-report.md) (playbook model).

## Documentation

| | |
|---|---|
| [01 System architecture](docs/architecture/01-system-architecture.md) | Context and container diagrams, escalation funnel, key flows, local topology, deviations from the specification |
| [02 Data model](docs/architecture/02-data-model.md) | ER diagrams, constraints, RLS design, indexes, ADX schema |
| [03 RBAC](docs/architecture/03-rbac.md) | Roles, permission matrix, agent principals, separation of duties |
| [04 Event schemas](docs/architecture/04-event-schemas.md) | CloudEvents envelope, telemetry, partitioning, bus topology, dedup and replay, detectors |
| [05 API](docs/architecture/05-api-spec.md) | REST conventions, endpoint catalog, MCP tools ([OpenAPI](contracts/openapi.json)) |
| [06 Agent design](docs/architecture/06-agent-design.md) | Orchestrator and specialists, tool gateway, limits, prompt-injection controls, RAG, evaluation |
| [07 Azure infrastructure](docs/architecture/07-azure-infrastructure.md) | Environments, SKUs, network, identities, observability, CI/CD, cost, free-tier runbook |
| [08 Milestones](docs/architecture/08-milestones.md) | Delivery plan M1–M11 |
| [ADRs](docs/adr/) | Seven decisions and their trade-offs |
| [Runbooks](docs/runbooks/) | Alert response, deploy and roll back, break-glass, local operations |
| [Security](docs/security/) | STRIDE threat model, OWASP ASVS L2 review |
| [Benchmarks](docs/benchmarks.md) · [Agent evaluation](docs/evaluation/agent-evaluation-report.md) | Measured results and their limits |
| [Validation records](docs/validation/) | What was checked at each milestone, and what was found |

## Development

```bash
make up          # Postgres, migrations and seed, then the API with auto-reload on :8000 (no containers for the app)
make web         # web app with hot reload on :5173
make workers     # streaming workers in one process (needs `make streaming`)
make check       # lint, strict type check, all backend tests, web checks: what CI runs, except e2e
make e2e         # Playwright end-to-end tests against the running stack
make demo-reset  # clean demo data for the container stack
make help        # everything else, including the benchmarks (make bench-*) and make infra-check
```

```
backend/            FastAPI service, domain logic, authorization, streaming workers, agents, action executor,
                    simulator, benchmarks, migrations, tests
frontend/           React web app (Vite, TypeScript, TanStack Query), Playwright e2e tests and the walkthrough
contracts/          OpenAPI 3.1 contract (generated; the web app's types come from it)
schemas/            Event contracts as JSON Schema (generated)
deploy/local/       Local bootstrap: Postgres roles, Event Hubs emulator config, simulator scenarios
bench/              Load-test harness (Locust, load script) and raw benchmark results
infra/              Terraform: bootstrap (state, GitHub OIDC), modules, envs/dev|staging|prod, envs/free
docs/               Architecture, ADRs, runbooks, security, benchmarks, evaluation, validation, demo script
.github/workflows/  ci, security, evals, infra, build (images, SBOM, provenance), deploy (manual, off by default)
```

## Status

Complete through [Milestone 11](docs/architecture/08-milestones.md). Not deployed: nothing in Azure is applied,
and the documented free-tier path ([doc 07 §10](docs/architecture/07-azure-infrastructure.md#10-tier-b-runbook-optional-free-tier))
was not taken, because it needs a credit card on file. Known limits are in each validation record. The main
ones: ADX is tested in CI only (its emulator does not run on Apple Silicon), the IoT Hub transport has not run
against a real hub, and the agents have not been evaluated with a real LLM.

## License

[MIT](LICENSE)
