# 01 — System Architecture

Status: **Approved (M0); implemented through M11** · Last updated: 2026-12-17

## 1. Purpose and scope

FactoryPulse AI is a multi-tenant manufacturing control tower. It takes in machine telemetry and business events from many factories, finds abnormal conditions with deterministic stream processing, groups them into incidents, and only then calls AI agents. The agents investigate and propose recovery actions. Humans approve those actions, and a separate executor service carries them out.

Design principles, in priority order:

1. **Security and tenant isolation first.** Each tenant boundary is enforced in at least two independent layers (API authorization plus PostgreSQL RLS, and API authorization plus ADX row-level security).
2. **Deterministic before generative.** Rules and statistics turn raw readings into anomalies. LLMs only see aggregated incidents.
3. **Agents propose; humans approve; services execute.** No agent identity holds an `approve` permission.
4. **One tool layer.** Agents, the MCP server and the REST API all call the same typed domain services, so authorization and auditing are written once.
5. **Local-first, cloud-faithful.** Every service runs locally against emulators or adapters with the same contracts used in Azure.

## 2. Context diagram

```mermaid
flowchart LR
  subgraph Users
    U1[Plant / Maintenance / Quality / Supply Chain staff]
    U2[Executives & Auditors]
    U3[Org & Platform Admins]
  end
  subgraph External
    SIM[Telemetry & ERP Simulator]
    MCPC[MCP clients<br/>e.g. Claude, VS Code, Copilot]
  end
  FP[(FactoryPulse AI)]
  ENTRA[Microsoft Entra ID]
  FOUNDRY[Microsoft Foundry<br/>Azure OpenAI deployments]

  U1 & U2 & U3 -->|HTTPS + Entra token| FP
  SIM -->|MQTT/AMQP device telemetry| FP
  SIM -->|ERP events via REST| FP
  MCPC -->|MCP streamable HTTP + OAuth| FP
  FP --> ENTRA
  FP --> FOUNDRY
```

## 3. Container diagram

```mermaid
flowchart TB
  subgraph Edge["Edge / Simulation"]
    SIMD[simulator<br/>Container Apps Job]
  end

  subgraph Ingest["Streaming plane"]
    IOT[Azure IoT Hub]
    EH[(Event Hubs<br/>telemetry · 32 partitions)]
    CAP[(ADLS Gen2<br/>Event Hubs Capture · Parquet)]
    SP[stream-processor<br/>windowing · rules · dedup]
    ADX[(Azure Data Explorer<br/>Telemetry · aggregates)]
  end

  subgraph Control["Control plane"]
    SB[(Service Bus<br/>topics & queues)]
    CORR[incident-correlator]
    AW[agent-worker<br/>LangGraph supervisor]
    EXE[action-executor]
    FN[Azure Functions<br/>timers · DLQ triage]
  end

  subgraph App["Application plane"]
    WEB[web<br/>React SPA]
    API[api<br/>FastAPI]
    MCP[mcp-server<br/>MCP SDK]
    PG[(PostgreSQL<br/>Flexible Server · RLS)]
    SRCH[(Azure AI Search<br/>SOPs · manuals · incidents)]
  end

  AOAI[Foundry / Azure OpenAI]
  KV[Key Vault]
  AI[Application Insights<br/>Azure Monitor]

  SIMD -->|device SDK| IOT -->|message route| EH
  SIMD -.->|gateway mode, benchmark| EH
  EH -->|Capture| CAP
  EH -->|cg: adx-ingest<br/>native data connection| ADX
  EH -->|cg: stream-processor| SP
  SP -->|machine_state upserts| PG
  SP -->|anomaly.detected| SB
  SB --> CORR -->|incident rows + outbox| PG
  CORR -->|agent.task.requested| SB
  SB --> AW
  AW -->|typed tools| API
  AW --> AOAI
  AW --> SRCH
  AW -->|approval requests| PG
  API --> PG
  API -->|KQL query functions| ADX
  API -->|approval.decided| SB
  SB --> EXE -->|domain services| PG
  FN --> PG
  FN --> SB
  WEB --> API
  MCP -->|domain services| PG
  Ingest & Control & App -.-> AI
  Control & App -.-> KV
```

### 3.1 Deployable services

| Service | Runtime | Scales on | Responsibility |
|---|---|---|---|
| `web` | nginx serving the Vite build (Container App) | HTTP | React SPA. Since M7: Executive Dashboard and Factory Overview (one `GET /dashboards/summary` read model), Production Lines, Predictive Maintenance, Quality, Supply Chain, Inventory and the Digital Twin view, beside the M3 pages. Since M8: Administration (Users and role grants, Roles and permissions matrix, Audit log with hash-chain verification, Technicians, Telemetry Simulator control, System Monitoring). Charts are plain SVG (no chart library); navigation shows only what the role can read. Since M9: notification bell, AI usage page (tokens, cost, budgets), dead-letter triage on System Monitoring, and the platform Break-glass access page with a session banner. The image runs nginx as the unprivileged `nginx` user and sends the security headers (CSP, HSTS, X-Frame-Options and others) on every location |
| `api` | FastAPI + Uvicorn | HTTP concurrency | REST API, authorization, domain services, ADX queries, SSE live updates |
| `mcp-server` | MCP Python SDK, low-level server, stateless streamable HTTP (as built, M6: `fp-mcp`, port 8001) | HTTP | Exposes the 12 read-only business tools. It calls the domain services through the agents' tool handlers (not the REST API), with the same authorization, RLS, Prompt Shields and audit |
| `stream-processor` | Python, `azure-eventhub` async consumer | Event Hubs lag (KEDA), planned. *As built: a fixed replica count (`min_replicas`, at most 4, never above the partition count); no event-driven scale rule yet (`infra/modules/platform/apps.tf`)* | Dedup, tumbling windows, feature extraction, rule/statistical detectors, machine state |
| `incident-correlator` | Python, Service Bus consumer | Queue depth | Groups anomalies into incidents, debounces, scores severity, applies per-org agent budgets. As built (M5) it also runs the **business rules** (`business-events` → defect-spike QUALITY and stock-out SUPPLY incidents) and the hourly **OEE rollup** timer (`production_metrics`). Since M9 it also hosts the **notifications** consumer (`notifications` queue → per-user in-app notifications for approvals, incident severity and action results) and the PRODUCTION schedule-adherence rule |
| `agent-worker` | Python, LangGraph | Queue depth (sessions) | Supervisor + specialist agents, run logging, approval proposals |
| `action-executor` | Python, Service Bus consumer | Queue depth | Idempotent execution of approved actions |
| `functions` | Azure Functions (Python, Flex Consumption) | Timer / Service Bus DLQ | Approval expiry sweep, scheduled ADX anomaly scan, DLQ triage and alerting. *Not built at M4; these jobs may run as Container Apps jobs instead (doc 07 §9). As built (M9), DLQ triage is human-driven: the API lists, inspects, replays and discards dead letters (audited), and a metric alert fires on DLQ depth* |
| `simulator` | Python CLI (`fp-sim`), and since M8 the `simulator` worker (`fp-worker simulator`; a scheduled Container Apps Job in Azure) | Queued runs | Deterministic telemetry + ERP scenario generation. The worker claims runs queued from the Simulator page (`simulator_runs`), streams them in real time, reports progress every 5 s and honours stop requests |

Every `fp-worker` process writes a heartbeat (`worker_heartbeats`, every 30 s) that the System Monitoring page reads, together with bus queue depth, dead letters, telemetry freshness and agent failure rate (M8).

All Python services live in one repo and share the `factorypulse` package: domain models, the authorization engine, event schemas and adapters. Each service is a separate entrypoint and image target.

## 4. The escalation funnel (why LLMs are not called per reading)

```mermaid
flowchart LR
  R["Raw readings<br/>~25k sensors · 5k msg/s"] --> W["10s / 60s windows<br/>per machine"]
  W --> D["Detectors<br/>threshold · rate-of-change ·<br/>rolling z-score · EWMA drift ·<br/>state/error codes"]
  D --> A["Anomalies<br/>~0.01–1 / s"]
  A --> C["Incident correlation<br/>group by machine/line · 15-min window ·<br/>debounce · severity score"]
  C --> I["Incidents<br/>~1–20 / hour / org"]
  I -->|severity ≥ HIGH<br/>or user request<br/>and budget available| G["Agent runs"]
```

* Detector thresholds come from **machine-model operating profiles** stored in PostgreSQL (`machine_models.operating_profile` JSONB), so each machine type is judged against its own normal range.
* An incident triggers at most **one automatic agent run** per update interval (default 15 min). Each org has an hourly agent-run budget and a daily token budget (`organizations.settings`). Once a budget is used up, incidents queue for manual investigation.
* A scheduled function runs ADX `series_decompose_anomalies` over 1-minute aggregates to catch slow degradation that windowed rules miss. It emits the same `anomaly.detected.v1` event.

## 5. Key flows

### 5.1 Telemetry → incident → proposal → approval → execution (the vertical slice)

```mermaid
sequenceDiagram
  autonumber
  participant S as Simulator
  participant EH as Event Hubs
  participant SP as stream-processor
  participant SB as Service Bus
  participant C as incident-correlator
  participant AG as agent-worker
  participant PG as PostgreSQL
  participant UI as React UI
  participant API as api
  participant X as action-executor

  S->>EH: telemetry.machine.v1 (key=machine_id)
  EH->>SP: batch (cg stream-processor)
  SP->>SP: dedup (machine_id, seq) · window · detect
  SP->>PG: upsert machine_state
  SP->>SB: anomaly.detected.v1 (topic anomalies)
  SB->>C: anomaly
  C->>PG: open/merge incident (+ outbox row, same txn)
  C->>SB: agent.task.requested.v1 (session=incident_id)
  SB->>AG: task
  AG->>API: get_machine_history / get_machine_anomalies / get_maintenance_history
  AG->>PG: agent_run + tool calls logged
  AG->>API: submit_approval_request(maintenance_work_order)
  API->>PG: approval_request PENDING (proposed_by_agent_run_id)
  UI->>API: GET /approvals?status=PENDING (Maintenance Manager)
  UI->>API: POST /approvals/{id}/decision {approve}
  API->>API: SoD checks (approver ≠ requester ≠ run initiator)
  API->>PG: APPROVED + audit_event (+ outbox)
  API->>SB: action.execute.v1 (idempotency_key)
  SB->>X: execute
  X->>PG: create maintenance_work_order · approval EXECUTED · audit
```

### 5.2 Transactional messaging

Every service that changes PostgreSQL and also publishes an event uses the **transactional outbox**. The domain row and an `outbox_events` row are written in one transaction. An outbox relay inside each service publishes pending rows to Service Bus, using the event id as `MessageId` so Service Bus duplicate detection drops repeats. Consumers are idempotent: they check `processed_messages (consumer, message_id)` before taking any side effect.

## 6. Technology decisions summary

| Concern | Decision | ADR |
|---|---|---|
| Agent orchestration | **LangGraph**; tools are framework-agnostic | [ADR-0001](../adr/0001-agent-orchestration-framework.md) |
| Stream processing | **Python stream-processor on Event Hubs**; ADX for analytics; Stream Analytics not used in v1 | [ADR-0002](../adr/0002-stream-processing.md) |
| Digital twin | **Application-level twin in PostgreSQL**, with DTDL-compatible export | [ADR-0003](../adr/0003-digital-twin.md) |
| Tenancy | **Shared schema, `organization_id` + RLS**, composite tenant FKs | [ADR-0004](../adr/0004-tenancy-and-rls.md) |
| Ingestion volume | **IoT Hub for device realism at dev volume; Event Hubs gateway path for 5k msg/s benchmarks** | [ADR-0005](../adr/0005-iot-hub-vs-gateway-ingestion.md) |
| AuthN/AuthZ | **Entra ID for identity; scoped RBAC in PostgreSQL** | [ADR-0006](../adr/0006-identity-and-scoped-authorization.md) |

## 7. Deviations from the master specification (explicit)

| Spec item | What we do instead / additionally | Reason |
|---|---|---|
| Azure Stream Analytics | Not in v1. Windowing and detection run in a tested Python service. | ASA cannot run in CI or locally with realistic tests. It is billed per SU-hour even when idle, and its detectors are hard to unit test. M10 measured one stream-processor process at 13,600 msg/s (2.7× the 5k target, [benchmarks §4.2](../benchmarks.md#42-consumer-capacity)), so ASA stays out. |
| Azure Digital Twins | Deferred. An app-level twin model with DTDL export instead. | ADT adds a second source of truth and sync cost for a hierarchy PostgreSQL already models. Spec §9 allows this. |
| Simulator → IoT Hub at 5k msg/s | IoT Hub path at dev volume; benchmark path goes straight to Event Hubs ("edge gateway" mode). | 5k msg/s ≈ 432M messages/day, which needs about 2× IoT Hub S3 units (on the order of US$5k/month list price, to be confirmed). |
| Entra multi-tenant per manufacturing org | Demo uses one Entra workforce tenant; org membership is mapped in the DB. The design is compatible with multi-tenant app registration or Entra External ID. | Avoids needing several customer Entra tenants for a demo. |
| Live Azure deployment | **Zero-cost delivery** ([ADR-0007](../adr/0007-zero-cost-delivery.md)): runs fully locally on emulators; full Terraform is validated but not applied; optional live link on Azure free tiers | Portfolio project with a US$0 budget |
| Azure OpenAI / Foundry | `ChatModel` adapter: Azure OpenAI when configured, otherwise **GitHub Models** (free, OpenAI-compatible) or **Ollama**; scripted fake model in tests | No free Azure OpenAI tier |
| Service Bus (tier B) | `EventBus` adapter with a **Postgres-backed queue** implementation (`SELECT … FOR UPDATE SKIP LOCKED`), same semantics: DLQ, max delivery, sessions-by-key, dedup | Service Bus has no free tier; its emulator needs an x86 SQL container |
| 5k msg/s / 50M-record benchmarks | Run locally against emulators; report states the hardware | No paid staging environment |

## 8. Local development topology

| Azure service | Local substitute | Notes |
|---|---|---|
| PostgreSQL Flexible Server | `postgres:16` container with `ltree`, `pgcrypto` | Same migrations; RLS fully exercised |
| Event Hubs | Official **Azure Event Hubs emulator** + Azurite | Checkpoints in Azurite blob |
| Service Bus | Postgres-backed `EventBus` adapter (`bus_messages`; doc 04 §3) | The official emulator needs an x86 SQL container, which is slow on Apple Silicon. The Service Bus adapter (M4, `bus/servicebus.py`) is selected with `FP_EVENT_BUS=servicebus`: outbox rows are relayed per destination and consumed by session receivers; its relay and consumer logic are tested against Postgres with a fake sender |
| Azure Data Explorer | `TimeSeriesStore` Postgres adapter (`ts_readings` + per-minute rollup `ts_minute`) | **Kustainer** (the ADX emulator) is x86-64 only and crashes under emulation on Apple Silicon (M2 finding). The ADX adapter (M4, `timeseries/adx.py` + `kql/schema.kql`) is tested against Kustainer in the CI `adx` job only |
| IoT Hub | No emulator; simulator `--transport eventhubs` | The IoT Hub transport (`--transport iothub`, M4) is unit-tested against a mocked hub (registration, SAS signing, batch format); it has not run against a real hub |
| Azure OpenAI | **Playbook model** by default (deterministic, offline, no tokens billed); GitHub Models (free) or Ollama via the `ChatModel` adapter; **scripted model** for tests | Unit/integration/E2E tests never call a live model. The eval harness (M6) runs the playbook by default and any provider by configuration |
| Entra ID | Local dev OIDC issuer (signed JWTs, same claims) | Refuses to start when `ENVIRONMENT=production`. The web app switches to MSAL sign-in with `FP_AUTH_MODE=entra` (runtime `config.js`) |
| Key Vault | `.env` (git-ignored) | Code reads settings through one `Settings` class |

### 8.1 As built locally

```mermaid
flowchart LR
  subgraph host["Laptop: docker compose"]
    subgraph PG["postgres:16"]
      direction TB
      APP[(tenant tables<br/>RLS)]
      BUSQ[(bus_messages<br/>Postgres EventBus)]
      TSR[(ts_readings · ts_minute<br/>TimeSeriesStore)]
    end
    SIMR[sim-runner<br/>fp-worker simulator] -->|AMQP| EHE[(Event Hubs emulator<br/>+ Azurite checkpoints)]
    EHE --> SP[stream-processor]
    EHE --> TSS[ts-sink]
    TSS --> PG
    SP -->|machine_state, anomalies| PG
    PG <--> COR[correlator]
    PG <--> AGW[agent-worker<br/>playbook model]
    PG <--> EXE[executor]
    WEB[web<br/>nginx :8080] -->|/api| API[api :8000]
    API <--> PG
    MCPS[mcp-server :8001] <--> PG
    API & SP & COR & AGW & EXE -.->|OTLP| OTEL[Aspire dashboard :18888]
  end
  DEMO[fp-demo / fp-sim<br/>on the host] -.-> EHE
  DEMO -.-> PG
```

Every arrow into `postgres` goes through the same adapters that talk to Service Bus and ADX in Azure
(`FP_EVENT_BUS`, `FP_TIMESERIES_BACKEND`). The benchmark overlay (`bench/compose.bench.yml`, `make bench-up`) points
the same services at a separate large-profile database.

`docker compose up -d` runs the whole slice locally: `postgres`, `migrate`, `api`, `stream-processor`, `ts-sink`, `correlator`, `agent-worker`, `executor`, `sim-runner` (the simulator worker, M8) and `web` (nginx serving the production build on http://localhost:8080 and proxying `/api`, SSE unbuffered), plus the Event Hubs emulator and Azurite. `make web` runs the Vite dev server with hot reload instead. `make demo` (`fp-demo incident`) raises a fresh overheating incident on the demo line in about 2 s, so the full flow can be shown without waiting for real-time telemetry.

## 9. Quality attributes and how they are addressed

| Attribute | Mechanisms |
|---|---|
| Security | Entra ID, scoped RBAC, RLS, ADX RLS, managed identities, no secrets in code, Key Vault, input validation, prompt-injection controls, cross-tenant test suite. Since M9: per-IP/user/org rate limits (429 + `Retry-After`) and a DB-enforced agent-run limit; audited, time-boxed, read-only break-glass access visible to the tenant (runbook `docs/runbooks/break-glass.md`); non-root containers and security headers; CodeQL, pip-audit, npm audit, gitleaks, Trivy and Bandit-style ruff rules in `security.yml`; STRIDE threat model and OWASP ASVS L2 review (`docs/security/`) |
| Reliability | Outbox, idempotent consumers, Service Bus DLQ + triage, Event Hubs checkpointing, retries with jittered backoff, timeouts everywhere |
| Observability | OpenTelemetry (traces, metrics) → Application Insights in Azure, the Aspire dashboard locally (OTLP); W3C `traceparent` carried in Event Hubs properties, CloudEvents and Service Bus messages, and stored on agent runs and approval requests so the trace resumes after a human decision (a span link records the approver's request); agent token/cost metrics. Since M9: three workbooks (streaming, agents tokens/cost, API and security) and log alerts for break-glass, agent budget, rate limiting and authorization denials |
| Scalability | Stateless services, KEDA scaling, Event Hubs partitioning by machine, ADX for time series, cursor pagination |
| Maintainability | One Python domain package, typed contracts (Pydantic ↔ JSON Schema ↔ generated TS types), ADRs, migration discipline |
| Cost | Dev profile with stop/start of ADX and Postgres, budgets and alerts, per-org LLM budgets |
