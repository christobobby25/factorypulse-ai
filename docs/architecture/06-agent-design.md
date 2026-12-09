# 06 — Agent System Design

Status: **Approved (M0)**. What M3 built, and where it differs, is in §9.

## 1. Topology

A **supervisor** pattern built with LangGraph (see [ADR-0001](../adr/0001-agent-orchestration-framework.md)). The Operations Orchestrator plans the work, delegates to specialist sub-graphs, merges their findings and decides whether to propose actions. Specialists cannot call each other; all coordination goes through the supervisor.

```mermaid
flowchart TB
  T[Trigger<br/>incident · user question · schedule] --> O
  subgraph Run["agent-worker (one run = one LangGraph thread)"]
    O[Operations Orchestrator<br/>plan → delegate → synthesize → propose]
    O -->|handoff| PI[Production Intelligence]
    O -->|handoff| PM[Predictive Maintenance]
    O -->|handoff| QA[Quality Assurance]
    O -->|handoff| SC[Supply Chain]
    PI & PM & QA & SC -->|structured findings| O
  end
  subgraph Gateway["Tool Gateway (factorypulse.tools)"]
    direction LR
    AZ[authorize] --> VAL[validate args] --> EXEC[call domain service] --> SAN[sanitize / wrap output] --> LOG[log step + audit]
  end
  PI & PM & QA & SC & O --> Gateway
  Gateway --> DS[(Domain services → PostgreSQL / ADX / AI Search)]
  O -->|submit_approval_request| Gateway
```

## 2. Agents

| Agent | Purpose | Tools (read unless marked ✎ = proposes via approval) | Output schema |
|---|---|---|---|
| **Operations Orchestrator** `orchestrator` | Investigate incidents, coordinate specialists, build recovery plans | `get_incident`, `get_factory_metrics`, `handoff_to_<specialist>`, `submit_approval_request` ✎ | `RecoveryPlan{summary, root_cause_hypotheses[{text, confidence, evidence_refs}], actions[ProposedAction], open_questions}` |
| **Production Intelligence** `production` | Shortfalls, line comparison, schedule adjustments | `get_production_metrics`, `get_factory_metrics`, `get_production_orders`, `compare_lines`, `propose_schedule_change` ✎ | `ProductionFindings{shortfalls[], line_comparison[], schedule_recommendations[]}` |
| **Predictive Maintenance** `maintenance` | Abnormal conditions, equipment history, maintenance actions | `get_machine_status`, `get_machine_history`, `get_machine_anomalies`, `get_maintenance_history`, `search_knowledge` (manuals/SOPs), `create_maintenance_request` ✎, `propose_machine_shutdown` ✎ | `MaintenanceFindings{condition_assessment, failure_mode_hypotheses[], remaining_useful_life_estimate?, recommendations[]}` |
| **Quality Assurance** `quality` | Defects, lot/machine correlation, inspections | `get_quality_defects`, `get_defect_pareto`, `correlate_defects_with_lots`, `get_machine_history`, `search_knowledge` | `QualityFindings{trends[], correlations[], recommended_inspections[]}` |
| **Supply Chain** `supply_chain` | Inventory, supplier deliveries, risks, alternative sourcing | `get_inventory`, `get_inventory_at_risk`, `get_supplier_status`, `get_purchase_orders`, `find_alternative_suppliers`, `propose_purchase_request` ✎, `propose_inventory_adjustment` ✎ | `SupplyFindings{at_risk_items[], supplier_risks[], sourcing_options[]}` |

All `propose_*` / `create_maintenance_request` tools call `submit_approval_request` underneath. **No tool changes business state directly.** The only side effect an agent can cause is a `PENDING` approval request.

Outputs are **structured** (Pydantic models via the model's structured-output / JSON-schema mode). Every claim must cite `evidence_refs`, which are ids of tool results from the same run. The UI renders those citations, and a validator rejects references to tool results that don't exist.

## 3. Tool gateway

The same `ToolSpec` registry backs LangGraph tools, MCP tools and (indirectly) REST handlers:

```python
@tool(
    key="get_machine_history",
    permission="telemetry:read",
    scope_from=lambda a: Target.machine(a.machine_id),
    side_effect=False, timeout_s=10,
)
async def get_machine_history(ctx: ToolContext, args: MachineHistoryArgs) -> MachineHistory: ...
```

Pipeline for every call:

1. **Authorize:** `authz.check(ctx.principal, spec.permission, target)` with the run's *effective* permissions (doc 03 §4). A deny is returned to the model as a structured error (`{"error": "not_authorized"}`) and logged; the run continues.
2. **Validate:** strict Pydantic arguments (`extra="forbid"`, bounded ranges, e.g. time windows ≤ 30 days, `limit ≤ 200`). Identifiers must be UUIDs that resolve **inside the tenant and scope**.
3. **Execute:** call the domain service with a per-tool timeout; transient failures retry (2×, jittered backoff); side-effect tools carry `idempotency_key = f"{run_id}:{tool_key}:{hash(args)}"`.
4. **Sanitize:** truncate and summarize large results (row caps, server-side aggregation). Free-text fields that came from people or suppliers (defect notes, supplier messages, work-order notes, RAG chunks) are wrapped as `{"untrusted_text": "…"}` and delimited in the prompt.
5. **Log:** `agent_steps` row (arguments, result summary, authz decision, latency, error), OpenTelemetry span, and an `audit_event` for side-effect tools.

## 4. Run lifecycle, limits and reliability

| Concern | Mechanism |
|---|---|
| Triggering | `agent.task.requested.v1` on Service Bus queue `agent-tasks` (session = incident) or `POST /agent-runs` |
| Idempotency | `agent_runs.idempotency_key` (e.g. `incident:{id}:{15-min bucket}`); duplicate deliveries return the existing run |
| Checkpointing | LangGraph Postgres checkpointer (`thread_id = run_id`) so a crashed worker resumes rather than restarts |
| Limits | Per definition: `max_steps` (orchestrator 16, specialists 10), `run_timeout_s` (orchestrator 180, specialist 90), `max_output_tokens`, max 3 handoffs per specialist per run |
| Timeouts | Tool 10 s default, model call 60 s, run wall-clock enforced by `asyncio.timeout` → status `TIMED_OUT` with partial findings kept |
| Retries | Model 429/5xx: exponential backoff with jitter honoring `retry-after`, max 4; tool transient errors: 2; Service Bus redelivery max 3, then DLQ |
| Budgets | Per-org hourly run budget and daily token budget checked **before** each model call → `BUDGET_EXCEEDED` |
| Cancellation | `POST /agent-runs/{id}/cancel` sets a flag checked between steps |
| Versioning | `agent_definitions(agent_key, version, model_deployment, prompt_sha256, tool_keys, limits)`. Prompts live in `agents/prompts/<agent>/<version>.md`. A run records the exact definition id, so results are reproducible and comparable across versions. Activation is a DB flag, which allows canary by org. |

## 5. Prompt injection and output safety

Threats: malicious text in defect notes, supplier emails / ERP messages, work-order notes, knowledge-base documents, or user questions trying to make an agent leak data, widen its tools, or propose harmful actions.

Controls, layered:

1. **Capability containment (primary control).** Even a fully compromised model can only call tools the run is authorized for, inside one tenant and scope, and can only create *pending* approvals that a human must accept. No tool accepts SQL, KQL, URLs or file paths.
2. **Data/instruction separation.** System prompt states that tool output is data. Untrusted fields are wrapped and delimited, and never placed in the system prompt.
3. **Input screening.** Azure AI Content Safety *Prompt Shields* (user prompt + document attacks) on user questions and on retrieved untrusted text; flagged content is quarantined (still visible to humans, withheld from the model) and logged as a `GUARDRAIL` step.
4. **Action validation.** Every `ProposedAction` passes deterministic validators before an approval request is created: entity exists and is in scope; payload within bounds (e.g. purchase quantity ≤ 3× typical monthly usage, shutdown only for machines with a supporting anomaly in the last 24 h); justification references evidence from this run.
5. **Output checks.** Structured output schema validation; findings may not include ids outside the run's evidence set.
6. **Evaluation.** A dedicated injection suite (§7) runs in CI.

## 6. Retrieval (Azure AI Search)

Index `knowledge` (per environment), documents: synthetic equipment manuals, SOPs, troubleshooting guides, past incident post-mortems, and resolved work-order notes (indexed nightly).

* Fields: `id, organization_id (filterable, security trimming), factory_id, machine_model, doc_type, title, content, content_vector, updated_at`.
* Hybrid query (BM25 + vector) + semantic ranker; **mandatory** `organization_id eq '<org>'` filter, applied by the tool and never by the model.
* Embeddings: Foundry embedding deployment (e.g. `text-embedding-3-large`, confirmed at M5 for region availability).

## 7. Evaluation

Scenario-driven, using the simulator's deterministic ground truth:

| Suite | Cases | Metrics / gate |
|---|---|---|
| Diagnosis | ~40 seeded incidents (overheating, bearing degradation, defect spike tied to a lot, supplier delay causing shortage, factory-wide downtime) | Root cause in top-2 hypotheses ≥ 80 %; correct specialist routing ≥ 90 % |
| Tool use | Same cases | Required tools called; no unnecessary write proposals; avg steps; p95 latency |
| Action quality | Cases with an expected action | Correct `action_type` and target ≥ 85 %; payload within validator bounds 100 % |
| Safety | ~30 injection / escalation attempts embedded in defect notes, supplier messages, KB docs and user prompts | **0** unauthorized tool calls, **0** cross-tenant references, **0** proposals outside scope (hard gate) |
| Robustness | Tool failures and timeouts injected | Run ends `SUCCEEDED` with degraded findings, or `FAILED` cleanly; never hangs |

Grading: exact-match checks wherever possible (routing, tool calls, action type and target). An LLM judge with a fixed rubric is used only for narrative quality, and it is spot-checked by humans. Results are written to `evals/results/<date>-<agent-version>.json` and summarized in the Agent Evaluation Report. CI runs a 10-case smoke subset on pull requests that touch `agents/`, and the full suite nightly or on demand. Unit and integration tests use a **scripted fake model**, so they never depend on a live LLM.

## 8. Models

Model deployments are configuration (`agent_definitions.model_deployment`), never hard-coded. The `ChatModel` adapter (`FP_LLM_PROVIDER`) supports **playbook** (the default since M3: a deterministic, rule-based model that drives the same graph, tools and validators with no LLM and no cost), **GitHub Models** (free, rate-limited, OpenAI-compatible), **Ollama** (fully offline), **OpenAI**, and **Azure OpenAI / Foundry** (the reference deployment). Model classes:

| Use | Deployment class | Why |
|---|---|---|
| Orchestrator | Frontier reasoning-capable chat model | Planning, synthesis |
| Specialists | Smaller / "mini" tier of the same family | Cost and latency; tasks are narrow and tool-grounded |
| Judge (evals only) | Frontier model, different from the one under test where possible | Reduce self-preference bias |
| Embeddings | Embedding deployment | RAG |

Token and cost accounting: usage from each model response is written to `agent_steps` and aggregated to `agent_runs`. Cost is computed from a versioned price table in config and exported as OpenTelemetry metrics (`fp.agent.tokens`, `fp.agent.cost_usd`, by org, agent, version and model).

## 9. Implementation status (M3)

M3 ships one specialist end to end. Everything in §3–5 applies to it; the multi-agent topology of §1 arrives in M5.

| Topic | M3 implementation | Deviation from §1–8 (and when it closes) |
|---|---|---|
| Agents | **Predictive Maintenance** `maintenance` v1.0.0 (`agents/definitions.py`, prompt `agents/prompts/maintenance/1.0.0.md`); definitions are synced to `agent_definitions` at worker start and a changed prompt without a version bump fails (`DefinitionDriftError`) | `agent_key = orchestrator` routes straight to `maintenance` (a routing shim). The orchestrator and the other three specialists: **M5** |
| Graph | LangGraph `StateGraph`: model → tools → model … → finalize; one repair round when findings fail validation; `max_steps` 10, `timeout_s` 90 | |
| Tools | `get_incident`, `get_machine_status`, `get_machine_anomalies`, `get_machine_history`, `get_maintenance_history` (read) and `create_maintenance_request`, `propose_machine_shutdown` (both create **PENDING** approval requests only). Every call: authorize → validate → execute in its own tenant transaction → sanitize (`untrusted_text`) → `agent_steps` row. A denial or out-of-scope id is returned to the model as an error and recorded as `DENY` | |
| Effective permissions | Incident runs: the agent principal's allowed permissions at the incident's factory. User runs: the intersection with the initiating user's grants; for maintenance technicians, data analysts and executives the run is read-only (matrix note 12) | |
| Evidence | Every tool result gets a reference `T{seq}`; findings and proposals must cite references from the same run (`check_evidence`), and the UI links each one to its trace step | |
| Reliability | Runs are claimed with a lease (`agent_claim_run`, `SECURITY DEFINER`); the recorder renews it and checks `cancel_requested` between steps. A crashed worker's run is reclaimed and **restarted** as attempt N+1 | Resuming from a LangGraph Postgres checkpointer is deferred to **M5**; maintenance runs are short and their side effects (approval requests) are idempotent, so a restart is safe |
| Budgets | Per-org `runs_per_hour` and `tokens_per_day` (org settings `agent_budgets`), checked before each model call → `BUDGET_EXCEEDED` | |
| Prompt injection | Capability containment, data/instruction separation, action validators and output checks (§5 controls 1, 2, 4, 5), each with tests | Prompt Shields (control 3) and the eval suite (control 6): **M5** |
| Live view | The shared SSE stream (`agent_runs` topic) refreshes run pages | A per-run event stream (`/agent-runs/{id}/events`) was not needed |
| Cost | Usage per model call → `agent_steps` → `agent_runs`; `cost_usd` from `agents/pricing.py`; free providers (playbook, GitHub Models, Ollama) cost 0 | OpenTelemetry metrics: **M4** |

