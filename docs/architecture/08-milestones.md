# 08 — Delivery Plan and Milestones

Status: **Delivered: M1–M11 complete (2026-12-17)**. Each milestone has a validation record in `docs/validation/`.

Each milestone ships working code, automated tests, documentation, local run instructions and a validation record (`docs/validation/Mx.md`: what was run, results, known gaps). The first three milestones build **one complete vertical slice**. Later milestones broaden it.

## Repository layout (target)

```
factorypulse-ai/
  backend/
    src/factorypulse/
      core/        settings, logging, telemetry (OTel), db session + tenant context
      authz/       permission engine, permissions.yaml (single source for matrix + seeds)
      domain/      assets, production, quality, maintenance, supply, approvals, audit (services + models)
      api/         FastAPI routers, schemas, middleware (auth, rate limit, problem+json)
      events/      CloudEvents envelope, Pydantic event models, outbox relay, consumers base
      timeseries/  TimeSeriesStore protocol: ADX + local adapters, KQL function catalog
      stream/      stream-processor: windows, detectors, dedup
      incidents/   correlator
      bus/         event bus (Postgres emulation of Service Bus locally; Service Bus adapter in M4)
      simulator/   fp-sim: fleet, machine physics, scenarios, transports, ground truth, evaluation
      tools/       ToolSpec registry + gateway (shared by agents & MCP)
      agents/      LangGraph graphs, prompts/, definitions, budgets
      executor/    approved action handlers
      mcp_server/  FastMCP app
    migrations/    Alembic
    tests/         unit/ integration/ security/ e2e/
  frontend/        Vite + React + TS + Tailwind + shadcn/ui + React Query + Recharts
  functions/       Azure Functions app (timers, DLQ)
  infra/           Terraform (see doc 07)
  adx/             KQL table, policy and function scripts (applied by migration job)
  schemas/         generated JSON Schemas for events
  contracts/       generated OpenAPI
  evals/           scenarios, graders, results
  bench/           Locust, ingestion load tests, results
  docs/            architecture/, adr/, runbooks/, validation/
  docker-compose.yml, Makefile, .github/workflows/
```

## Simulator design (summary)

* **Deterministic:** each `(seed, profile, scenario, start_time)` gives byte-identical output. Uses `numpy.random.Generator(PCG64)` with sub-streams derived per machine (`SeedSequence.spawn`), so adding machines does not change existing machines' series.
* **Profiles:** `small` (2 orgs · 3 factories · 12 lines · 120 machines · 600 sensors), `medium` (5 · 10 · 100 · 1,000 · 5,000), `large` (50 factories · 500 lines · 5,000 machines · 25,000 sensors). Org and factory counts are configurable independently.
* **Machine physics (lightweight):** each machine model has nominal ranges and couplings: load drives RPM, which drives power and temperature (first-order lag); vibration rises with bearing wear; shift patterns, warm-up, planned stops and sensor noise and dropout (`quality=BAD`).
* **Scenarios** are composable timed perturbations: `gradual_degradation` (bearing wear → vibration EWMA drift → temperature), `sudden_failure`, `overheating`, `abnormal_vibration`, `production_defects` (defect-rate spike tied to a material lot), `supplier_disruption` and `material_shortage` (ERP events through the API), `factory_downtime` (utility loss → all machines `STOPPED`/`OFFLINE`).
* **Outputs:** live (IoT Hub device SDK, Event Hubs gateway, stdout/file) and **history backfill** (Parquet / direct ADX ingestion for 50M+ records), plus a ground-truth manifest per run.
* **Rate control:** events/s target with token-bucket pacing; speed-up factor for compressed time.
* **Where it lives (M2):** the backend package `factorypulse.simulator`, not a separate top-level package. It shares the event models and the asset registry, and `fp-sim evaluate` runs the real stream processor in-process. M2 ships the live Event Hubs and JSON Lines transports and five scenarios (`overheating`, `gradual_degradation`, `abnormal_vibration`, `sudden_failure`, `factory_downtime`) plus a `mixed` preset and YAML scenario files. M4 adds the IoT Hub transport (`--transport iothub`: one gateway device over the HTTPS device API, no device SDK). M10 adds history backfill (`fp-sim backfill`: the live engine's physics, `COPY` from worker processes) and gateway batching (`--per-event`).

## Milestones

| # | Milestone | Scope | Exit criteria |
|---|---|---|---|
| **M0** | Architecture *(this)* | Architecture, ER, RBAC, events, API, agents, infra plan, ADRs | Reviewed and approved by the project owner |
| **M1** ✅ | Foundations: tenancy and security core | Monorepo skeleton; docker compose (Postgres); FastAPI app with settings, logging and OTel; Alembic migrations for identity, RBAC and asset hierarchy plus RLS; authz engine with `permissions.yaml`; local dev OIDC issuer; asset APIs (factories → sensors); seed generator (small profile); CI (lint, types, unit, integration, migration up/down, RLS coverage) | Cross-tenant, RLS, matrix-conformance and escalation suites green; `make up && make seed` gives a running API with 2 orgs |
| **M2** ✅ | Telemetry and streaming | Simulator (deterministic, `overheating`, `gradual_degradation`, `sudden_failure`); Event Hubs emulator transport; stream-processor (dedup, windows, 4 detectors, `machine_state` upsert); `TimeSeriesStore` (local adapter; Kustainer does not run on Apple Silicon, so the ADX adapter moved to M4); anomalies → Service Bus emulator → correlator → incidents (outbox, idempotent consumers, DLQ); telemetry and incident APIs | Ground-truth test: scenarios detected with precision/recall ≥ targets and p95 detection latency recorded locally; replay produces no duplicates |
| **M3** ✅ | Vertical slice: agent → approval → execution → UI | Tool gateway; Predictive Maintenance agent (LangGraph, Foundry model via config, scripted fake for tests); approval workflow with full SoD; action-executor (maintenance work order, machine shutdown record); audit hash chain; React app: Login, Machine Monitoring (live SSE), Incident view, Agent Activity (trace), Approvals, Work Orders | End to end locally: run `overheating` → incident → agent proposes work order → Maintenance Manager approves → work order exists → audit trail complete. Playwright E2E test of this flow. **First demo.** |
| **M4** ✅ | Infrastructure as code (zero-cost) | Full tier-C Terraform (modules + dev/staging/prod configs, managed identities, OIDC); `infra.yml` CI validation; tier-B free-tier config; OpenTelemetry tracing end to end locally (Aspire dashboard container). Carried in from M2/M3: ADX adapter (Kustainer in CI), Service Bus adapter (outbox relay, session consumers), `GET /lines/{id}/health`, IoT Hub transport, agent token/cost metrics. Also `build.yml` (multi-arch, Trivy, SBOM, provenance), `deploy.yml` (manual, off by default) and Entra sign-in in the web app | `terraform validate` + tflint + Checkov green in CI; one trace spans reading → execution locally; optional free-tier deploy documented |
| **M5** ✅ | Operations domains | Production orders, metrics rollups, quality inspections and defects, suppliers, POs, inventory, movements; remaining scenarios (defects, supplier disruption, material shortage, factory downtime); schedule, purchase and inventory approvals + executor handlers | All 5 approval types end to end; scenario evals for each domain |
| **M6** ✅ | Multi-agent and MCP | Orchestrator + Production, Quality and Supply Chain agents; AI Search knowledge index; Content Safety Prompt Shields; budgets; agent versioning; MCP server (12 tools, Entra OAuth); evaluation harness + first report | Eval gates met (doc 06 §7); MCP tools pass the same security suite as the REST API |
| **M7** ✅ | Dashboards and digital twin | Executive Dashboard, Factory Overview, Production Lines, Predictive Maintenance, Quality, Supply Chain, Inventory pages; Digital Twin graph view (hierarchy + FEEDS relationships + live state) and DTDL export. Carried in from M5: SHIFT and DAY production rollups (plus seeded hourly history). The PRODUCTION schedule-adherence rule moves on to M9 (it needs a new business-signal kind, a scenario and eval cases, not dashboard work) | All core pages backed by real APIs with filters, search, pagination, loading and error states; responsive |
| **M8** ✅ | Administration | User Management, RBAC Management, Audit Logs (with hash-chain verification), Telemetry Simulator control, System Monitoring pages. Also: technician administration (`PATCH /technicians/{id}` and a Technicians page), simulator runs queued from the web app and executed by a `simulator` worker (scheduled job in Azure), worker heartbeats. Notifications and DLQ replay move to M9 | Admin flows covered by E2E tests and security suite |
| **M9** ✅ | Hardening and observability | Carried in from M5/M7: the PRODUCTION schedule-adherence rule. Carried in from M8: notifications (the `notifications` subscriptions on `business-events` and `approval-events`) and DLQ replay. Workbooks and alerts; rate limiting; token and cost dashboards; DLQ triage UI; security scans clean or triaged; threat model doc; break-glass procedure | Dashboards populated from real traffic; OWASP ASVS L2 checklist reviewed |
| **M10** ✅ | Performance (local) | Large-profile seed and 50M-record backfill; 5k msg/s ingestion; detection latency; time-series query benchmarks; Locust 100 concurrent users; agent latency | `docs/benchmarks.md` with measured results and the hardware used |
| **M11** ✅ | Portfolio packaging | Final architecture diagrams; runbooks; demo script and 3–5 min recorded walkthrough; README polish; optional free-tier live link. As built: the as-built local diagram (doc 01 §8.1) and a README architecture diagram; runbooks for alert response, deploy and roll back, and local operations; `docs/demo-script.md` and `make walkthrough` (a captioned recording of the demo flow plus the README screenshots); README rewritten for a first-time reader; MIT license. The live link was not taken (ADR-0007 update) | Public repo with video, docs complete |

Re-ordered 2026-12-10 (owner decision): **operations domains (M5) come before multi-agent and MCP (M6)**, because the Production, Quality and Supply Chain agents need that data to be evaluated on anything real.

## Open questions for the project owner

Decided 2026-12-09: **zero-cost delivery** (ADR-0007). The rest, all closed:

1. **GitHub:** decided 2026-12-17: public repository `christobobby25/factorypulse-ai`, published at M11.
2. **Agent framework:** LangGraph (ADR-0001), as built.
3. **Optional live link (tier B):** decided 2026-12-17: not taken, because of the credit-card requirement (ADR-0007 update).
