# Demo script (about 4 minutes live, 3½ recorded)

A walkthrough of FactoryPulse AI for someone seeing it for the first time: what it does, the one flow that
matters most (a machine fault becomes an approved, audited work order), and why it is safe to let an AI agent near
production systems. It runs entirely on a laptop with no cloud account and no LLM key.

`make walkthrough` plays this script in a browser and records it: a silent video with on-screen captions,
`docs/media/walkthrough.mp4` (about 3½ minutes, 1600 × 900), plus the README screenshots in `docs/images/`. It
streams healthy telemetry on the Lansing plant first, so dashboards show live state. Narrate over the recording, or
follow the script live; the times below are for a live demo.

## Before you start

```bash
docker compose up -d --build     # the whole stack; web app on http://localhost:8080
make seed                        # first run only
```

Then, right before the demo, get a clean state (no leftover incidents or approvals):

```bash
make demo-reset   # stops the workers, reseeds, starts them again (about 30 s)
```

`make walkthrough` does that reset itself. Browser at 1600 × 900 or larger, zoom 100 %.

## Script

| Time | Screen | Do | Say |
|---|---|---|---|
| 0:00 | **Sign in** | Show the identity picker | "FactoryPulse is a multi-tenant control tower for manufacturers. Two customer organizations, one demo identity per role. In Azure this is Entra ID; locally a dev issuer signs the same tokens." |
| 0:15 | **Executive dashboard** (Executive) | Sign in as Executive, Acme. Point at the OEE KPIs and factory cards | "An executive sees OEE, open incidents, quality and supply risk across every factory, from one read model." |
| 0:35 | **Digital twin** | Open it, click a machine | "The plant as a graph: hierarchy, which machine feeds which, and live state from telemetry. Exported as DTDL, so it can move to Azure Digital Twins." |
| 0:55 | (terminal) | `make demo` | "Now a fault. This injects overheating on a machine. Readings go through the real stream processor, the same detectors that run on live telemetry, and it raises an incident in about two seconds." |
| 1:05 | **Machine monitoring** (Maintenance manager) | Sign out, sign in as Maintenance Manager, open Machine monitoring and the hot machine | "Live state streams in over server-sent events. This conveyor is running hot." |
| 1:15 | **Incidents** | Open the new incident | "Rules and statistics turn readings into anomalies, and anomalies into incidents. No LLM has been called yet: that is deliberate, it is far cheaper and more predictable." |
| 1:25 | **Agent run** | Open the agent run from the incident | "Only now does an agent investigate. Every step is a typed tool call through the same authorization as the API: machine history, anomalies, maintenance records, the SOP library. The findings cite the tool calls they rely on, T1, T2…" |
| 2:05 | **Approval** | Open the proposal | "The agent cannot act. It proposes: here, a maintenance work order with priority and reasoning. No agent identity holds an approve permission, and the requester, the approver and whoever started the run must be different people." |
| 2:20 | **Approval** (Executive) | Sign in as Executive, open the same approval | "An executive can see it but not decide it. Approval rights belong to specific roles, and never to the requester." |
| 2:35 | **Approval → work order** (Maintenance manager) | Sign back in as Maintenance Manager, Approve | "A human approves. A separate executor service performs the action, exactly once, using an idempotency key, and the work order now exists." |
| 2:55 | **Audit log** (Org admin) | Sign in as Org Admin, Audit log, **Verify hash chain** | "Every step, by every kind of actor, system, agent and user, is in a hash-chained audit log. Verification recomputes the chain." |
| 3:15 | **AI usage** | Open it | "Token use, estimated cost and per-organization budgets. When a budget is spent, incidents still open but agents stop." |
| 3:30 | **System monitoring** | Open it | "Workers report heartbeats; queue depth, dead letters with replay, and telemetry freshness are here. In Azure the same signals feed Application Insights workbooks and alerts." |
| 3:50 | **API docs** (`/api/v1/docs`) | Show briefly | "Everything in the UI is a documented REST API, also exposed to AI clients through an MCP server with the same security tests. The Azure deployment is in Terraform, validated in CI; benchmarks and the threat model are in the repo." |
| 4:05 | End | | |

## Points to have ready for questions

* **Why not call the LLM on every reading?** The escalation funnel: 5,000 readings a second become a few
  incidents an hour. Doc 01 §4.
* **Tenant isolation.** API authorization plus Postgres row-level security, with a cross-tenant test suite over
  every endpoint and MCP tool. Doc 03, `backend/tests/security`.
* **Prompt injection.** Tool results are data, not instructions; Prompt Shields on untrusted text; agents have
  no write tools except proposing. Doc 06.
* **Performance.** 13,600 msg/s through one detection process; 12 of 12 faults detected with no false
  positives; p95 170 ms for 100 concurrent API users, all on one laptop. [Benchmarks](benchmarks.md).
* **Why not deployed?** Zero-cost project ([ADR-0007](adr/0007-zero-cost-delivery.md)): the Azure architecture is
  complete in Terraform and validated in CI, and the free-tier path is documented (doc 07 §10).
* **Using a real model.** `FP_LLM_PROVIDER=github` (GitHub Models, free) or `ollama`; the default playbook model is
  deterministic and offline, so the demo never depends on an external service.
