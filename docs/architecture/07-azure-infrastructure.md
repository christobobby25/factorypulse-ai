# 07 — Azure Infrastructure Plan

Status: **Revised 2026-12-09: zero-cost delivery** ([ADR-0007](../adr/0007-zero-cost-delivery.md)). **Built at M4 (2026-12-10):** tiers B and C exist in `infra/` and pass `make infra-check`; §9 records what was built and where it differs from the plan, and §10 is the optional tier-B runbook.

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

Terraform layout (as built at M4):

```
infra/
  bootstrap/          state account (GZRS, Entra-only, versioned, locked), API + SPA app registrations,
                      GitHub OIDC deployer per environment and a read-only plan identity
  modules/            network, observability, keyvault, registry, postgres, eventhubs, iothub, adx,
                      servicebus, storage, containerapps, ai (Foundry/OpenAI, Search, Content Safety),
                      identity, budget, and platform (composes all of them for one tier-C environment)
  envs/dev|staging|prod/   tier C: one `platform` module call + terraform.tfvars (SKUs, feature flags)
  envs/free/          tier B (§10)
  scripts/            tf.sh (Terraform in Docker), check.sh (fmt, validate, tflint, Checkov),
                      entra-principals.sql (manual equivalent of `fp-db upgrade-azure`)
  .tflint.hcl, .checkov.yaml
```

Pins: Terraform `>= 1.9, < 2.0` (CI uses 1.17.3), `hashicorp/azurerm ~> 4.81`, `hashicorp/azuread ~> 3.10`, `hashicorp/random ~> 3.9`; modules accept `>= 4.81, < 5.0`. Every root commits its `.terraform.lock.hcl`. No `azapi` resource was needed. Functions were dropped from the build (§9).

## 2. Resource inventory (dev → prod)

| Component | dev | prod | Notes |
|---|---|---|---|
| Resource groups | `rg-fp-dev` | `rg-fp-prod` (+ `rg-fp-prod-net`) | |
| Log Analytics + App Insights | PerGB, 30 d, daily cap | PerGB, 90 d | Workspace-based App Insights |
| Key Vault | Standard, RBAC mode, purge protection | Same + private endpoint | Only secrets that cannot be MI-based (e.g. 3rd-party keys); **no DB passwords** |
| Container Registry | Basic | Premium (private endpoint, geo-replication optional) | Images signed / attested in CI |
| Container Apps Environment | Consumption | Workload profiles + VNet integration | Apps: web, api, mcp-server, stream-processor, incident-correlator, agent-worker, action-executor; Jobs: simulator, migrations, replay |
| PostgreSQL Flexible Server | Burstable B2s, 32 GB, PG16, Entra auth only | General Purpose D2ds_v5, zone-redundant HA, private access (VNet) | `azure.extensions = LTREE,PGCRYPTO,BTREE_GIST`; built-in PgBouncer enabled |
| Event Hubs | Standard, 2 TU (auto-inflate 10), hub `telemetry` 32 partitions, Capture → ADLS | **Standard, 4 TU, auto-inflate to 10** (M10: ~3 MB/s at 5k msg/s with gateway batching; [benchmarks §8](../benchmarks.md#8-what-these-numbers-mean-for-azure)) | Entra auth only (`local_auth_enabled = false`) |
| IoT Hub | **S1, 1 unit** (400k msg/day) | S1–S2 depending on device count | Route `telemetry` → Event Hubs custom endpoint; device identities for a sample of machines |
| Azure Data Explorer | **Dev (No SLA) Standard_E2a_v4**, stop when idle | Standard_E2ads_v5 × 2 (M10 could not measure ADX locally: confirm in the staging run) | Event Hubs data connection (MI), streaming ingestion off by default (batching policy 30 s) |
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
| `id-fp-api` | AcrPull; Key Vault Secrets User; PostgreSQL Entra principal → `fp_app`; ADX database **Viewer** (queries via functions); Storage Blob Data Reader (`exports`). **No Service Bus role** (as built): the API writes outbox rows in its own transaction and the workers' relays send them (§9) |
| `id-fp-mcp` | AcrPull; Key Vault Secrets User; PostgreSQL → `fp_app`; ADX Viewer; Cognitive Services User (Content Safety, Prompt Shields). As built (M6): the identity always exists; the `mcp` container app and its ADX and Content Safety grants are created only when `mcp_resource_url` is set, because the OAuth resource URL must be known before the app exists |
| `id-fp-stream` | AcrPull; Event Hubs Data Receiver (`telemetry`); Storage Blob Data Contributor (`eh-checkpoints`); Service Bus Data Sender (`anomalies`); PostgreSQL → `fp_ingest` |
| `id-fp-correlator` | Service Bus Data Receiver (`anomalies`, `business-events`) and Sender (`agent-tasks`); PostgreSQL → `fp_app`. As built (M5): receives on the `business-events/business-rules` subscription; the executor sends `business-events` (it relays the API's outbox rows too) |
| `id-fp-agent` | Service Bus Data Receiver (`agent-tasks`); Cognitive Services OpenAI User; Search Index Data Reader; Cognitive Services User (Content Safety); PostgreSQL → `fp_app`; ADX Viewer |
| `id-fp-executor` | Service Bus Data Receiver (`action-execution`); PostgreSQL → `fp_app` |
| `id-fp-func` | Service Bus Data Owner on DLQ triage only; PostgreSQL → `fp_app`; ADX Viewer |
| `id-fp-sim` | IoT Hub Registry Contributor (registers its gateway device, then sends with that device's SAS key; tier B); Event Hubs Data Sender (gateway mode, tier C) |
| ADX cluster system MI | Event Hubs Data Receiver (`telemetry`, cg `adx-ingest`); Storage Blob Data Reader (external tables) |
| GitHub OIDC (`gh-fp-<env>`) | Federated credential `repo:<owner>/factorypulse-ai:environment:<env>`; Contributor + User Access Administrator **scoped to the env resource group** (with ABAC condition limiting assignable roles); AcrPush |

PostgreSQL local auth (passwords) is **disabled** in all environments. Workloads obtain Entra tokens via `DefaultAzureCredential` / `ManagedIdentityCredential`.

## 5. Observability

* OpenTelemetry SDK in every Python service, all sending to one App Insights per env (`azure-monitor-opentelemetry-exporter`, Entra auth). Locally the same spans go over OTLP to the .NET Aspire dashboard (`docker compose` service `otel`, UI on http://localhost:18888). Browser telemetry is not built yet.
* `traceparent` is propagated through HTTP, Event Hubs application properties and Service Bus message properties, so one trace links reading → anomaly → incident → agent run → approval → execution.
* Structured JSON logs with `trace_id`, `org_id`, `service`, `version`; **no PII or prompt text** in logs by default (prompt capture is an opt-in debug flag, redacted).
* Custom metrics. Built at M4: `fp.detection.latency_ms` (event ts → anomaly published), `fp.anomalies.detected`, `fp.agent.runs{status}`, `fp.agent.run.duration_ms`, `fp.agent.tokens`, `fp.agent.cost_usd`, `fp.bus.messages`, `fp.actions.executed`. Added at M9: `fp.api.rate_limited{limiter}`, `fp.api.authz_denied{permission}`, `fp.approval.time_to_decision_s{action_type}`, `fp.notifications{kind}`, `fp.bus.dead_letters.resolved{action,queue}`, `fp.security.break_glass{event}`. Not built: `fp.telemetry.events_in` and `fp.stream.lag_seconds` (Event Hubs' own metrics and `fp.detection.latency_ms` cover them).
* Azure Monitor **Workbooks** (Terraform-managed JSON). As built (M9, `infra/modules/observability`, `azurerm_application_insights_workbook` with a `jsonencode`d KQL tile list): **streaming** (detection latency p50/p95, anomalies by type, bus messages by queue and outcome, dead letters resolved), **agents, tokens and cost** (runs by agent and status, tokens by model, daily cost, run duration p95, approval time to decision), **API and security** (requests and 5xx, p95 latency by route, 429s by limiter, 403s by permission, break-glass events, notifications). Database and Service Bus views use the resources' built-in Insights blades instead of custom workbooks. In the app itself, the **AI usage** page (`GET /agent-runs/usage`) and **System monitoring** show the same token, cost, queue and dead-letter figures per tenant.
* Alerts. Log alerts (scheduled queries over App Insights, every 5 min over 15 min): `agent-failure-rate` > 10 %, `api-5xx` > 2 %, `stream-lag` (detection p95 > 60 s), and from M9 `break-glass` (severity 1, any session opened), `agent-budget` (≥ 3 runs stopped by budget), `rate-limited` (> 500 429s), `authz-denied` (> 100 403s). Metric alerts sit with their resources: Service Bus `DeadletteredMessages` > 0 (servicebus module) and Postgres CPU > 80 % (postgres module). All route to the `ops` action group.

## 6. API throttling

* Edge: Container Apps has no native rate limiting, so it is done in the app. **Decided at M9: in-process token buckets per replica**, not Postgres or Redis. A database round trip per request would cost more than the protection is worth at this scale, and Redis is a paid service. Buckets (`core/ratelimit.py`), each with a burst of 2 × the rate:

  | Bucket | Key | Default | Where checked |
  |---|---|---|---|
  | IP | client address (right-most `X-Forwarded-For` entry when `FP_RATE_LIMIT_TRUST_FORWARDED=true`, set behind nginx and the Container Apps ingress) | 50 req/s | first middleware, before authentication; `/healthz` and `/readyz` exempt |
  | user, reads | token `oid` | 20 req/s | before any database work |
  | user, writes | token `oid` | 5 req/s | before any database work |
  | organization | org id | 200 req/s | after the principal loads |
  | agent runs | user | 2 new top-level runs per minute | in the database under an advisory lock, so **exact across replicas** |
  | MCP tool calls | user | as user reads | in `fp-mcp`; returns a `rate_limited` tool error |

  Refusals are `429` problems with `Retry-After` and are counted (`fp.api.rate_limited`). The limitation: with *n* API replicas a client can reach *n* × a per-replica limit. Settings are `FP_RATE_LIMIT_*`; tests turn limiting off except in `test_hardening.py`.
* Agent and model level: per-org run and token budgets (doc 06). Foundry deployment TPM quotas act as the outer limit.
* Prod option (not deployed, ADR-0007): Front Door Standard with WAF rate-limit rules in front of `web`, `api` and `mcp` makes the edge limit global. Chosen over API Management Consumption, which adds per-call cost and latency for little else this design needs.

## 7. CI/CD (GitHub Actions)

| Workflow | Trigger | Jobs |
|---|---|---|
| `ci.yml` | PR, push to main | ruff, mypy (strict on `factorypulse`), pytest unit; ESLint, `tsc --noEmit`, Vitest; integration tests with docker compose (Postgres, Event Hubs + Service Bus emulators, Kustainer); migration up/down; RLS coverage; security tests; OpenAPI / JSON Schema drift check |
| `security.yml` ✅ (M9) | PR, push to main, weekly (Mondays) | CodeQL `security-extended` (Python, TypeScript, Actions); `pip-audit --strict` on the locked runtime dependencies; `npm audit --audit-level=high`; gitleaks on the full history (CLI image); Trivy filesystem scan (lockfiles, Dockerfiles, secrets; SARIF to code scanning); ruff's bandit rules. Accepted findings live in `.gitleaksignore`, `.trivyignore` and the workflow's pip-audit ignore list, each with its reason (and in `docs/security/asvs-l2.md` §15). Images are scanned in `build.yml`, Terraform by Checkov in `infra.yml` |
| `build.yml` ✅ | PR (build + scan), main (push) | amd64 build scanned by Trivy (fixable HIGH/CRITICAL or a secret fails; `trivy-secret.yaml` allows only the published Azurite key), then buildx amd64 + arm64 → GHCR with SBOM, `mode=max` provenance and a signed `attest-build-provenance` attestation |
| `infra.yml` ✅ | PR / push on `infra/**` | `infra/scripts/check.sh`: `terraform fmt -check`, `init -backend=false` + `validate` for every root, `tflint --recursive` (azurerm ruleset), Checkov. No Azure credentials. Plan/apply live in `deploy.yml` |
| `deploy.yml` ✅ | manual only, runs only when repo variable `DEPLOY_ENABLED=true` | OIDC login; migrate job with the new image; `terraform apply -var image_tag=<sha>` (state stays the source of truth instead of `az containerapp update`); smoke test (`/healthz`, `/config.js`, `/api/v1/me` → 401); on failure re-apply the previous tag |
| `evals.yml` ✅ | PR touching agents, evals, incident rules or migrations (11-case smoke); nightly and manual (full, 80 cases) | `fp-eval` against a Postgres service container; the playbook model by default, so no key and no cost. Results and the report are uploaded as an artifact. A live-model run (GitHub Models or Azure OpenAI) is the same command with `FP_LLM_PROVIDER` set |
| `smoke.yml` (planned) | post-deploy, scheduled hourly in prod | Health, login with a test principal, read endpoints, simulator mini scenario → anomaly → incident visible |

Authentication to Azure uses **only** GitHub OIDC (`azure/login` with federated credentials). No client secrets are stored in GitHub.

## 8. Cost model for tier C (reference only, not incurred)

The rough monthly list prices below assume dev runs ~10 h/day on weekdays, with ADX and Postgres stopped otherwise. They were **not** re-priced at M4: nothing in tier C is deployed (ADR-0007), so the figures stay planning estimates; verify with the Azure Pricing Calculator before any apply.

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

The 5k msg/s benchmark needs a **time-boxed** staging deployment (hours, not weeks). M10's local measurements ([benchmarks](../benchmarks.md)) size it: 4 Event Hubs TUs with auto-inflate (3 MB/s in, two consumer groups out), 2 stream-processor replicas, and ADX at the planned size, to be confirmed there. It is budgeted and reported separately. As noted in ADR-0005, sending 5k msg/s **through IoT Hub** would need about 2× S3 units (on the order of thousands of US$ per month), which is why the benchmark uses the gateway path.

## 9. As built at M4: differences from the plan

| Area | Plan (§1–§7) | Built | Why |
|---|---|---|---|
| Service Bus sends | Each workload sends directly | **Transactional outbox**: `publish()` writes a `bus_messages` row in the caller's transaction (`sb:<destination>`); each worker runs an `OutboxRelay` for the destinations it may send to (`FP_SERVICEBUS_RELAY_DESTINATIONS`, derived from the same grant list as the RBAC assignments) | No lost or phantom events when a DB commit and a send disagree; the API needs no Service Bus role |
| Service Bus receives | Peek-lock | Session receivers per entity; `processed_messages` makes handling exactly-once; poison messages dead-letter after `max_delivery_count` | Ordered per key (incident, approval) and idempotent |
| Database auth | Entra only | `FP_DATABASE_AUTH=entra`: engines fetch a token per connection (`core/db.py`); the migrate job runs `fp-db upgrade-azure`, which upgrades the schema and maps each workload identity to `fp_app` / `fp_worker` (`FP_DB_PRINCIPALS`) | Same RLS roles as local; no password anywhere |
| Deployer rights | Contributor + User Access Administrator | Contributor + **Role Based Access Control Administrator** with a condition limiting the roles it can assign | Narrower than UAA |
| Functions | Flex Consumption app | Not built; timer jobs run as Container Apps jobs or inside workers | One less runtime; revisit at M9 |
| Registry | ACR | ACR in tier C; GHCR images when `image_repository` is set (tier B always; `deploy.yml` always) | GHCR is free for public images |
| ADX | Event Hubs data connection | Schema and stored functions in `backend/src/factorypulse/timeseries/kql/schema.kql`; the app queries only through functions with `declare query_parameters`. Verified against Kustainer in CI only (Kustainer is x86-only) | Parameterised, tenant-filtered queries |
| Simulator runs (M8) | Manual simulator job | Tier C adds a scheduled job, `simulator-runner` (`fp-worker simulator --drain`, cron every minute, sim identity mapped to `fp_worker`): it claims runs queued from the Simulator page, streams them and exits when none is left. The containerapps module's jobs accept an optional `schedule` (schedule trigger instead of manual). Tier B is unchanged: a per-minute job would use up the Container Apps free grant, so there the existing manual `simulator` job stays the way to send telemetry | No always-on replica; the web app only queues a row, so the API needs no rights over jobs |
| Checkov | All checks | 221 passed, 0 failed, 40 skipped. Every skip is inline or in `infra/.checkov.yaml` with its reason (e.g. Premium-only features in dev, CMK not adopted) | Explicit risk acceptance |

## 10. Tier B runbook (optional, free tier)

Nothing here is required for the project; it is the documented path to a live link at US$0. Quotas change, so re-check them first.

**Prerequisites:** an Azure subscription with no paid commitments, a GitHub fork with GHCR images built by `build.yml` (make the packages public), a free Neon project, and optionally a GitHub Models token.

1. **Budget first.** `infra/envs/free` creates a US$1 monthly budget on its resource group; set `budget_contact_emails`. Check the IoT Hub F1 quota (8,000 messages/day: the simulator job sends one line every 5 s for 15 minutes) and the Container Apps monthly grant (the stream processor is the one always-on replica, at 0.25 vCPU).
2. **Bootstrap** (once, as a subscription Owner, locally): `infra/scripts/tf.sh -chdir=infra/bootstrap init && … apply -var github_repository=<owner>/<repo>`. Copy `terraform output github_variables` into the GitHub environment `free` as variables (`AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `TF_STATE_ACCOUNT`). None are secrets.
3. **Neon.** Create database `factorypulse` and, in its SQL editor, the roles from `deploy/local/postgres-init.sql` with strong passwords, plus an owner role `fp_owner` that owns the database (migrations run as it). The extensions `ltree`, `pgcrypto` and `btree_gist` are created by the migrations. Put the three URLs (`owner`, `app`, `worker`, with `sslmode=require`) in the environment secret `TF_VAR_DATABASE_URLS` as an HCL/JSON map.
4. **Optional ADX free cluster.** Create it at dataexplorer.azure.com, run `schema.kql` there as yourself, then grant the workload identities (client ids from `terraform output identities`): `.add database <db> ingestors ('aadapp=<stream client id>;<tenant id>')` and `.add database <db> viewers (…)` for `stream`, `api` and `agent`. Set `adx_cluster_uri` and `adx_database`. Without it, time series stay in Postgres.
5. **Deploy.** Set repository variable `DEPLOY_ENABLED=true`, `BUDGET_CONTACT_EMAILS` and `BUDGET_START_DATE`, then run **deploy** with environment `free` and a commit SHA built by `build.yml`. The first run applies everything; later runs migrate, roll forward and smoke-test.
6. **Sign-in.** Tier B ships with `FP_AUTH_MODE=dev` (demo identities). For Entra sign-in set the web app's `FP_AUTH_MODE=entra`, `FP_ENTRA_TENANT_ID`, `FP_ENTRA_CLIENT_ID` (the SPA) and `FP_ENTRA_API_SCOPE` (`api://<api client id>/access_as_user`), set the API's `FP_AUTH_MODE=entra`, `FP_ENTRA_TENANT_ID` and `FP_ENTRA_AUDIENCE` (`api://<api client id>`), and add `https://<web fqdn>/` to the bootstrap variable `web_redirect_uris` (the `factorypulse-web` SPA's redirect URIs). Users must exist in `users` with a role assignment (seed or admin API).
7. **Tear down** with `terraform destroy` in `infra/envs/free`; the state account in `rg-fp-tfstate` costs cents per month and can be deleted with the bootstrap root (remove its management lock first).
