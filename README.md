# FactoryPulse AI

A multi-tenant manufacturing intelligence and operations platform on Microsoft Azure. It ingests industrial telemetry in real time and detects anomalies with deterministic stream processing. Supervisor-based AI agents then investigate incidents and propose recovery actions, which only take effect after human approval.

> **Status: Milestone 2 (telemetry and streaming) complete** ([M2 validation](docs/validation/M2.md) · [M1](docs/validation/M1.md)). Built as a zero-cost portfolio project: it runs fully locally, and the Azure reference architecture is written in Terraform and validated in CI ([ADR-0007](docs/adr/0007-zero-cost-delivery.md)). See the [delivery plan](docs/architecture/08-milestones.md).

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
                MCP server│                    agent-worker (LangGraph supervisor)
                         │                                │ proposes
                         └── approvals (human) ─► action-executor
```

## Quick start

Requirements: Docker, [uv](https://docs.astral.sh/uv/), make.

```bash
make up          # start Postgres, apply migrations, seed demo tenants, run the API on :8000
make test        # 262 tests: unit, integration, security (cross-tenant, RLS, RBAC matrix), streaming e2e
make check       # lint + strict type check + tests (what CI runs)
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

## Repository layout

```
backend/            FastAPI service, domain logic, authorization, streaming workers, simulator, migrations, tests
deploy/local/       Local-only bootstrap: Postgres roles, Event Hubs emulator config, simulator scenarios
schemas/            Event contracts as JSON Schema (generated: `fp-schemas export`)
docs/architecture/  Design package (01–08)
docs/adr/           Architecture decision records
docs/validation/    Per-milestone validation records
.github/workflows/  CI
```
