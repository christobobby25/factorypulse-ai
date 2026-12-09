# 07 — Azure Infrastructure Plan

Status: **Revised 2026-12-09: zero-cost delivery** ([ADR-0007](../adr/0007-zero-cost-delivery.md)).

## 0. Cost strategy (read first)

This is a portfolio project with a **US$0 budget**. The infrastructure is therefore delivered in three tiers:

| Tier | What runs | Cost | Status |
|---|---|---|---|
| **A. Local (primary)** | Full platform in docker compose: Postgres, Event Hubs emulator + Azurite, Postgres-backed event bus (Service Bus semantics), Postgres time-series adapter (ADX adapter tested against Kustainer on x86 CI), all services, React UI. LLM via GitHub Models (free, rate-limited) or Ollama, or the scripted fake model in tests. | $0 | Default for development, demos, benchmarks |
| **B. Azure free tier (optional live link)** | Container Apps (monthly free grant, scale to zero), IoT Hub **F1** consumed through its built-in Event Hubs-compatible endpoint (no paid Event Hubs), ADX **free cluster**, AI Search **Free**, Functions free grant, Log Analytics free ingestion allowance; Postgres on an external free host (e.g. Neon); LLM via GitHub Models. Service Bus is replaced by the Postgres-backed queue adapter. | $0 within quotas; **set a US$1 budget alert first** | Optional; quotas must be re-checked before deploying |
| **C. Full Azure reference architecture** | Everything in §2 onward | See §8 | **Written in Terraform and validated in CI (`fmt`, `validate`, `tflint`, Checkov), never applied** unless the owner later funds it |

Code reaches every Azure dependency through adapter interfaces: `EventBus`, `TelemetryIngress`, `TimeSeriesStore`, `ChatModel`, `KnowledgeIndex`. Moving between tiers is configuration only.

Sections 1–8 below describe **tier C**, the reference architecture. All SKUs, limits and prices are planning assumptions from published Azure documentation and must be re-validated before any apply.

## 1. Environments

| Env | Purpose | Lifecycle | Region (proposed) |
|---|---|---|---|
| `dev` | Integration and demo | Always deployable; ADX and Postgres **stopped outside working hours** | One region with Foundry model availability (e.g. Sweden Central or East US 2; confirm at M4) |
| `staging` | Pre-prod, performance tests | Created on demand for M10 benchmark runs, destroyed after | Same as prod |
| `prod` | Live demo | Long-lived, minimal SKUs plus private networking | Same |

Terraform layout:

```
infra/
  modules/            network, observability, keyvault, postgres, eventhubs, iothub, adx,
                      servicebus, storage, containerapps, functions, ai (foundry/openai, search,
                      content-safety), identity, budgets
  envs/dev|staging|prod/
    main.tf           composes modules
    terraform.tfvars  SKUs, capacity, feature flags
    backend.tf        azurerm backend (Entra auth, per-env state container)
  bootstrap/          state storage account, GitHub OIDC app registration + federated credentials
```

Provider: `hashicorp/azurerm` 4.x and `hashicorp/azuread` 3.x (exact pins chosen at M4). `azapi` only where azurerm lacks a resource (e.g. some Foundry project features).

## 2. Resource inventory (dev → prod)

| Component | dev | prod | Notes |
|---|---|---|---|
| Resource groups | `rg-fp-dev` | `rg-fp-prod` (+ `rg-fp-prod-net`) | |
| Log Analytics + App Insights | PerGB, 30 d, daily cap | PerGB, 90 d | Workspace-based App Insights |
| Key Vault | Standard, RBAC mode, purge protection | Same + private endpoint | Only secrets that cannot be MI-based (e.g. 3rd-party keys); **no DB passwords** |
| Container Registry | Basic | Premium (private endpoint, geo-replication optional) | Images signed / attested in CI |
| Container Apps Environment | Consumption | Workload profiles + VNet integration | Apps: web, api, mcp-server, stream-processor, incident-correlator, agent-worker, action-executor; Jobs: simulator, migrations, replay |
| PostgreSQL Flexible Server | Burstable B2s, 32 GB, PG16, Entra auth only | General Purpose D2ds_v5, zone-redundant HA, private access (VNet) | `azure.extensions = LTREE,PGCRYPTO,BTREE_GIST`; built-in PgBouncer enabled |
| Event Hubs | Standard, 2 TU (auto-inflate 10), hub `telemetry` 32 partitions, Capture → ADLS | Standard or Premium (PU) based on M10 results | Entra auth only (`local_auth_enabled = false`) |
| IoT Hub | **S1, 1 unit** (400k msg/day) | S1–S2 depending on device count | Route `telemetry` → Event Hubs custom endpoint; device identities for a sample of machines |
| Azure Data Explorer | **Dev (No SLA) Standard_E2a_v4**, stop when idle | Standard_E2ads_v5 × 2 (or as M10 dictates) | Event Hubs data connection (MI), streaming ingestion off by default (batching policy 30 s) |
| Storage (ADLS Gen2) | Standard LRS, HNS on | ZRS | Containers: `telemetry-capture`, `eh-checkpoints`, `knowledge-docs`, `exports` |
| Service Bus | **Standard** | **Premium 1 MU** | Private endpoints require Premium; dev uses public endpoint + Entra auth + no SAS |
| Azure Functions | Flex Consumption, Python | Same + VNet integration | Timer: approval expiry, ADX anomaly scan, rollups; Service Bus DLQ trigger |
| Microsoft Foundry (AI Services + project) | Model deployments: orchestrator, specialist, embeddings (Standard / Global Standard) | Same, provisioned throughput only if justified | Keyless (MI → `Cognitive Services OpenAI User`) |
| Azure AI Search | Basic | Standard S1 | Semantic ranker; MI access |
| Azure AI Content Safety | S0 | S0 | Prompt Shields |
| Entra ID | App regs: `factorypulse-api` (app roles not used for scope; scopes `access_as_user`), `factorypulse-web` (SPA, PKCE), `factorypulse-mcp`, GitHub OIDC apps per env | Same | |
| Budgets & alerts | Monthly budget with 50/80/100 % alerts | Same | |

## 3. Network

* **dev:** public endpoints restricted to Entra auth, no shared keys or SAS, IP allow-lists where supported, TLS 1.2+. This keeps dev cheap; Service Bus Standard and the ADX Dev SKU are not private-endpoint friendly or cost-effective.
* **prod:** hub-less single VNet `10.40.0.0/16` with subnets `snet-aca` (/23, delegated), `snet-pe` (private endpoints), `snet-pg` (delegated to Flexible Server), `snet-func`. Private endpoints and Private DNS zones for Key Vault, ACR, Storage, Event Hubs, Service Bus (Premium), AI Search, Foundry, ADX. Public network access disabled on data services. Ingress only via Container Apps external ingress for `web`/`api`/`mcp` (optionally fronted by Front Door + WAF; a cost decision).

## 4. Identity and access (no secrets)

User-assigned managed identities, one per workload, with least-privilege data-plane roles:

| Identity | Role assignments |
|---|---|
| `id-fp-api` | AcrPull; Key Vault Secrets User; PostgreSQL Entra principal → `fp_app`; ADX database **Viewer** (queries via functions); Service Bus Data Sender (`approval-events`, `action-execution`, `agent-tasks`, `business-events`); Storage Blob Data Reader (`exports`) |
| `id-fp-mcp` | AcrPull; PostgreSQL → `fp_app`; ADX Viewer |
| `id-fp-stream` | AcrPull; Event Hubs Data Receiver (`telemetry`); Storage Blob Data Contributor (`eh-checkpoints`); Service Bus Data Sender (`anomalies`); PostgreSQL → `fp_ingest` |
| `id-fp-correlator` | Service Bus Data Receiver (`anomalies`, `business-events`) and Sender (`agent-tasks`); PostgreSQL → `fp_app` |
| `id-fp-agent` | Service Bus Data Receiver (`agent-tasks`); Cognitive Services OpenAI User; Search Index Data Reader; Cognitive Services User (Content Safety); PostgreSQL → `fp_app`; ADX Viewer |
| `id-fp-executor` | Service Bus Data Receiver (`action-execution`); PostgreSQL → `fp_app` |
| `id-fp-func` | Service Bus Data Owner on DLQ triage only; PostgreSQL → `fp_app`; ADX Viewer |
| `id-fp-sim` | IoT Hub Data Contributor (device registry for sample devices) or device X.509 certs; Event Hubs Data Sender (gateway mode); API client credential for ERP feed |
| ADX cluster system MI | Event Hubs Data Receiver (`telemetry`, cg `adx-ingest`); Storage Blob Data Reader (external tables) |
| GitHub OIDC (`gh-fp-<env>`) | Federated credential `repo:<owner>/factorypulse-ai:environment:<env>`; Contributor + User Access Administrator **scoped to the env resource group** (with ABAC condition limiting assignable roles); AcrPush |

PostgreSQL local auth (passwords) is **disabled** in all environments. Workloads obtain Entra tokens via `DefaultAzureCredential` / `ManagedIdentityCredential`.

## 5. Observability

* OpenTelemetry SDK in every Python service (`azure-monitor-opentelemetry` distro) and in the browser (App Insights JS SDK, or OTel web), all sending to one App Insights per env.
* `traceparent` is propagated through HTTP, Event Hubs application properties and Service Bus message properties, so one trace links reading → anomaly → incident → agent run → approval → execution.
* Structured JSON logs with `trace_id`, `org_id`, `service`, `version`; **no PII or prompt text** in logs by default (prompt capture is an opt-in debug flag, redacted).
* Custom metrics: `fp.telemetry.events_in`, `fp.stream.lag_seconds`, `fp.stream.anomalies`, `fp.detection.latency_ms` (event ts → anomaly published), `fp.agent.runs{status}`, `fp.agent.latency_ms`, `fp.agent.tokens`, `fp.agent.cost_usd`, `fp.approval.time_to_decision_s`, `fp.api.authz_denied`.
* Azure Monitor **Workbooks** (Terraform-managed JSON): Streaming throughput & latency; Agent operations (runs, failures, tokens, cost); API latency & errors; Database performance (Flexible Server metrics + Query Store); Service Bus depth & DLQ.
* Alerts: stream lag > 60 s, DLQ > 0, agent failure rate > 10 % over 15 min, API 5xx > 2 %, Postgres CPU > 80 %, budget thresholds.

## 6. API throttling

* Edge: Container Apps has no native rate limiting, so it is done in the app: `api` uses a token-bucket middleware keyed by `user_id` and `org_id` (Redis is avoided in v1; buckets live in Postgres via an `UNLOGGED` table, or in process per replica with conservative limits; revisited in M9). Defaults: 20 req/s per user and 200 req/s per org for reads; 2 agent runs/min per user.
* Agent and model level: per-org run and token budgets (doc 06). Foundry deployment TPM quotas act as the outer limit.
* Prod option: Azure API Management (Consumption tier) or Front Door WAF rate rules in front of `api` and `mcp`, decided at M9 based on cost.

## 7. CI/CD (GitHub Actions)

| Workflow | Trigger | Jobs |
|---|---|---|
| `ci.yml` | PR, push to main | ruff, mypy (strict on `factorypulse`), pytest unit; ESLint, `tsc --noEmit`, Vitest; integration tests with docker compose (Postgres, Event Hubs + Service Bus emulators, Kustainer); migration up/down; RLS coverage; security tests; OpenAPI / JSON Schema drift check |
| `security.yml` | PR, nightly | CodeQL (Python, TS), `pip-audit`, `npm audit`, Trivy image scan, gitleaks, Checkov/tfsec on `infra/` |
| `build.yml` | main | Docker buildx multi-arch → GitHub Container Registry (free for public repos), SBOM + provenance attestation |
| `infra.yml` | PR on `infra/**` | `terraform fmt -check`, `validate`, `tflint`, Checkov (no Azure credentials needed). `plan`/`apply` jobs exist but are disabled until a subscription is configured |
| `deploy.yml` | manual only (tier B/C), disabled by default | OIDC login, run migration job, `az containerapp update --image …:sha` (revision-based), smoke tests, auto-rollback to previous revision on failure |
| `evals.yml` | PR touching `agents/` (smoke subset, fake model); manual (full) | Full suite against GitHub Models (free tier, rate-limited) or Azure OpenAI when configured |
| `smoke.yml` | post-deploy, scheduled hourly in prod | Health, login with a test principal, read endpoints, simulator mini scenario → anomaly → incident visible |

Authentication to Azure uses **only** GitHub OIDC (`azure/login` with federated credentials). No client secrets are stored in GitHub.

## 8. Cost model for tier C (reference only, not incurred)

The rough monthly list prices below assume dev runs ~10 h/day on weekdays, with ADX and Postgres stopped otherwise. **Verify with the Azure Pricing Calculator at M4; actuals will be reported in M10.**

| Item | Assumption | Est. US$/month |
|---|---|---|
| ADX Dev SKU | ~220 h | 60–120 |
| PostgreSQL B2s | ~220 h compute + storage | 25–40 |
| Event Hubs Standard 2 TU | always on | ~45 |
| IoT Hub S1 | 1 unit | ~25 |
| Service Bus Standard | base + ops | ~10 |
| Container Apps (consumption) | scale to zero off hours | 10–40 |
| AI Search Basic | always on | ~75 |
| Foundry model usage | budget-capped | 20–100 |
| Log Analytics / App Insights | daily cap 1 GB | 10–40 |
| Storage, Key Vault, ACR Basic, Functions | | ~15 |
| **Total** | | **≈ 300–500** |

The 5k msg/s benchmark needs a **time-boxed** staging deployment (hours, not weeks): ~6–10 Event Hubs TUs, larger ADX, and more stream-processor replicas. It is budgeted and reported separately. As noted in ADR-0005, sending 5k msg/s **through IoT Hub** would need about 2× S3 units (on the order of thousands of US$ per month), which is why the benchmark uses the gateway path.
