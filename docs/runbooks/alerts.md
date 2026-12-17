# Runbook: alert response

**Audience:** on-call engineers for a deployed FactoryPulse environment.
**Source of the alerts:** `infra/modules/observability` (log alerts over Application Insights, evaluated every 5 min
over 15 min) and the metric alerts in the `servicebus` and `postgres` modules. All route to the `ops` action group
(doc 07 §5). The three workbooks (streaming; agents, tokens and cost; API and security) have the panels referred to below.

Locally there is no Azure Monitor. The same signals are in the Aspire dashboard (<http://localhost:18888>, OTLP),
the **System monitoring** page and the container logs (`make logs`).

## Quick reference

| Alert | Sev | Fires when | First look |
|---|---|---|---|
| [`break-glass`](#break-glass) | 1 | Any break-glass session opens | [break-glass runbook](break-glass.md) §6 |
| [`stream-lag`](#stream-lag) | 2 | Detection latency p95 > 60 s | Streaming workbook; System monitoring → telemetry freshness |
| [`api-5xx`](#api-5xx) | 2 | API 5xx > 2 % (≥ 50 requests) | API workbook → requests and failures, then traces |
| [`agent-failure-rate`](#agent-failure-rate) | 2 | > 10 % of agent runs FAILED or TIMED_OUT (≥ 5 runs) | Agent activity page → failed runs → trace |
| [`authz-denied`](#authz-denied) | 2 | > 100 HTTP 403s | API workbook → 403 by permission |
| [DeadletteredMessages](#dead-letters) | 2 | Any Service Bus dead letter | System monitoring → Dead letters (Service Bus Explorer in Azure) |
| [Postgres CPU](#postgres-cpu) | 2 | CPU > 80 % | Query Performance Insight |
| [`agent-budget`](#agent-budget) | 3 | ≥ 3 runs stopped by budget | AI usage page |
| [`rate-limited`](#rate-limited) | 3 | > 500 HTTP 429s | API workbook → 429 by limiter |

---

## break-glass

A platform administrator opened a session into a customer organization. This alert is expected whenever break-glass
is used; its purpose is to make sure someone confirms the session is legitimate. Match the session (the alert
carries `session_id`, `target_org` and `ticket`) to a real ticket; if none matches, end it and follow
[break-glass §6](break-glass.md#6-if-something-goes-wrong).

## stream-lag

**Meaning:** anomalies are reaching the bus more than a minute after the reading that caused them. Detection is
the platform's core promise, so treat this as degraded service.

1. **Is telemetry arriving at all?** Check **System monitoring → Telemetry and agents**: `stale` machines mean readings stopped
   at the source (simulator, gateway or IoT Hub route), which is not a processing problem. In Azure, check the
   Event Hubs *Incoming messages* metric.
2. **Is the processor behind?** In the streaming workbook, compare detection latency with Event Hubs *Incoming
   messages*. A step up in incoming traffic with rising latency means the processor needs more capacity. The
   `stream-processor` app has no event-driven scale rule yet (planned in doc 01 §3.1: Event Hubs lag via KEDA),
   so it runs at `min_replicas`: raise it in `infra/modules/platform/apps.tf` (up to `max_replicas`, 4, and never
   above the partition count) and apply. Also check that the hub's throughput units are not capped
   (*ThrottledRequests* > 0 means raise TUs or enable auto-inflate; doc 07 sets 4 TU, auto-inflate to 10).
3. **Is it stuck?** Detection latency flat at a high value with incoming traffic normal usually means one replica
   is restarting in a loop. Check the app's restart count and console logs for the exception. A poison message does
   not stop the processor (it is logged and skipped), so a crash loop points to configuration or a dependency
   (Postgres, Service Bus, checkpoint storage).
4. **Downstream:** if detection latency is fine but incidents are late, the lag is in the correlator. Check the
   `anomalies` subscription's active message count and the `correlator` app.

Measured local baseline: about 1 s from reading to anomaly, ~2–3 s processor lag at 2,500 msg/s
([benchmarks §4–5](../benchmarks.md)). Anything above 10 s for a sustained period is worth a look even below
the alert threshold.

## api-5xx

1. Open the API workbook → **Requests and failures** and **Latency p95 by route**. One route failing points to a
   code path; all routes failing points to a dependency.
2. Open a failing request in Application Insights (*Failures* → sample) and follow the trace: the exception and
   the failing dependency (Postgres, ADX, Service Bus) are on it.
3. **All routes, database errors:** check Postgres availability and connections (`/readyz` returns 503 when the
   database is unreachable, so the Container App will also show unhealthy replicas). See [Postgres CPU](#postgres-cpu).
4. **After a deploy:** if the rise started with a new revision, roll back
   ([deploy and roll back §3](deploy-and-rollback.md#3-roll-back)).
5. **Time-series routes only:** ADX may be stopped (the dev environment stops it out of hours) or throttling
   queries.

## agent-failure-rate

1. Open **Agent activity**, filter by status FAILED and TIMED_OUT, and open a few runs. The run's `error` and its
   step trace show where it stopped.
2. Common causes:
   * `internal error: …`: an exception in the worker. The run row stores its `trace_id`: search for it in
     Application Insights to see the exception.
   * Model errors or timeouts: the model endpoint is failing or slow (`FP_LLM_TIMEOUT_S`, default 60 s). Check the
     Azure OpenAI deployment's metrics (429 and 5xx) and quota.
   * `agent definition not available in this worker`: the worker image is older than the agent definition in the
     database. Deploy the matching image.
3. Failed runs do not take any action: nothing reaches the executor without a human approval. A failure means
   incidents are waiting without an investigation. Once the cause is fixed, start a new run from the incident
   (**Incidents → Investigate with AI**, `POST /incidents/{id}/investigate`).

## authz-denied

A burst of 403s can be a client bug (a new page calling an endpoint its role cannot use), a misconfigured role
grant after an administrator change, or someone probing for access.

1. API workbook → **403 by permission** shows which permission. Every denial is also written to the
   organization's audit chain with the actor, so **Administration → Audit log** shows who.
2. One user, many permissions, unusual routes: treat as possible probing. Disable the user (**Administration →
   Users**, or `PATCH /users/{id}` with `status=DISABLED`), tell the organization administrator, and check the
   audit log for that user's recent actions.
3. Many users of one role, one permission: usually a role or UI change. Compare with the permission matrix
   (doc 03, **Administration → Roles**) and the latest deploy.

## dead-letters

A message failed delivery `FP_SERVICEBUS_MAX_DELIVERY` times (default 5) and was moved to the dead-letter queue.
Nothing is lost, but whatever it carried (an anomaly, an agent task, a notification, an approved action) has not
happened yet.

1. **System monitoring → Dead letters** lists them with the queue, the error and the delivery count
   (`GET /system/dead-letters`; needs `system_monitoring:read`). In Azure with Service Bus the API returns 409:
   use Service Bus Explorer in the portal for the same information.
2. Open the message (`GET /system/dead-letters/{seq}`) and read the error. Fix the cause first (a bad deploy, a
   dependency that was down, a data problem), otherwise a replay fails the same way.
3. Then **Replay** (`POST …/replay`) to put it back on its queue with a fresh attempt budget, or **Discard**
   (`POST …/discard`) if it is obsolete (for example an anomaly for an incident already closed). Both need
   `system_monitoring:execute` and are audited.
4. **`action-execution` messages cannot be replayed from here.** Use **Retry execution** on the approval request
   (`POST /approvals/{id}/retry-execution`). It re-checks the approval before running the action again, and the
   executor's idempotency key stops it from running twice.

## postgres-cpu

1. Azure portal → the Flexible Server → *Query Performance Insight*: the top queries by CPU.
2. A time-series query at the top (`ts_readings`, `ts_minute`) means the Postgres time-series adapter is in use
   where ADX should be (`FP_TIMESERIES_BACKEND`). The benchmarks show why that store does not scale past the
   cache ([benchmarks §3](../benchmarks.md#3-time-series-queries)).
3. Many short queries from the API at a steady high rate: check for a client polling hard (the 429 panel) and the
   replica count.
4. If CPU stays above 90 % and the service is degrading, scale the server up one SKU (Terraform variable in the
   environment, then `terraform apply`). It restarts the server: expect a short outage.

## agent-budget

At least three agent runs in 15 minutes were refused because the organization reached its budget (default 20 runs
per hour, 2,000,000 tokens per day). Incidents still open, but they are not investigated automatically.

1. **AI usage** page (or `GET /agent-runs/usage`): runs and tokens per day, by agent and model, and the budget.
2. Unusual volume usually means an incident storm: many incidents from one cause, such as a line going offline.
   Look at the incident list. If the incidents are real, the budget is doing its job.
3. To change the budget, an organization administrator sends `PATCH /organizations/current` with
   `If-Match: <version>`. **`settings` is replaced as a whole**: read the current settings first and send them
   back with `agent_budgets` changed, for example `{"settings": {…, "agent_budgets": {"runs_per_hour": 40,
   "tokens_per_day": 2000000}}}`.

## rate-limited

More than 500 requests in 15 minutes were refused with 429. Limits are per IP (50 rps), per user (20 read and 5
write rps), per organization (200 rps), with a burst factor of 2, plus 2 agent runs per minute per user
(`FP_RATE_LIMIT_*`).

1. API workbook → **429 by limiter**: which limit, then the callers in the request telemetry.
2. One integration client or script: ask its owner to back off (`Retry-After` is on every 429).
3. Real users hitting the per-organization limit during normal use: raise `FP_RATE_LIMIT_ORG_RPS` for the
   environment and redeploy. Limits are held per replica (`core/ratelimit.py`), so the effective limit grows
   with the replica count.
4. Many IPs, one pattern, no valid tokens: an attack. Rate limiting is doing its job; consider a WAF rule at the
   front door.
