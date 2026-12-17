# 04 — Event Schemas and Messaging

Status: **Approved (M0)**; implemented through M3 (Postgres-backed bus, §3)

## 1. Envelope

All control-plane events (Service Bus) use **CloudEvents 1.0** (structured JSON mode). High-volume telemetry on Event Hubs uses a compact body, with CloudEvents attributes carried as **Event Hubs application properties**. This avoids repeating the envelope in every payload.

| Attribute | Example | Notes |
|---|---|---|
| `specversion` | `1.0` | |
| `id` | `0193a6c4-…` (UUIDv7) | Also the Service Bus `MessageId`, used for duplicate detection |
| `source` | `/factorypulse/stream-processor` | Emitting service |
| `type` | `com.factorypulse.anomaly.detected.v1` | Versioned; breaking changes create `.v2` |
| `time` | RFC 3339 UTC | |
| `subject` | `machines/{machine_id}` | |
| `dataschema` | `https://schemas.factorypulse.dev/anomaly.detected.v1.json` | JSON Schema stored in repo `schemas/` |
| `orgid` *(ext)* | UUID | **Required.** Consumers set tenant context from this and verify it against referenced entities |
| `factoryid` *(ext)* | UUID | Routing / filtering |
| `traceparent` *(ext)* | W3C trace context | End-to-end distributed tracing |
| `idempotencykey` *(ext)* | `anomaly:{machine}:{detector}:{window_start}` | Business-level dedup key |

Schemas are written as Pydantic models in `factorypulse.events`. JSON Schema files are **generated** from those models and checked in. CI fails if generated and committed schemas drift apart. Schema evolution is additive-only within a version: new optional fields are fine; removing, renaming or changing a type means a new version.

## 2. Telemetry (Event Hubs `telemetry`)

One message per **machine per tick**, carrying all of that machine's sensor readings. With 5,000 machines at 1 Hz this gives 5,000 msg/s and ~25,000 readings/s.

`com.factorypulse.telemetry.machine.v1`

```json
{
  "event_id": "0193a6c4-5f1e-7c2a-9d1b-3a1f0c9e8b77",
  "org_id": "…", "factory_id": "…", "line_id": "…", "machine_id": "…",
  "seq": 1843221,
  "ts": "2026-12-08T14:03:21.000Z",
  "state": "RUNNING",
  "operating_hours": 18234.51,
  "production_count": 902113,
  "error_code": null,
  "readings": [
    {"sensor_id": "…", "type": "TEMPERATURE", "value": 71.42, "unit": "degC", "quality": "GOOD"},
    {"sensor_id": "…", "type": "VIBRATION",   "value": 3.18,  "unit": "mm/s",  "quality": "GOOD"},
    {"sensor_id": "…", "type": "PRESSURE",    "value": 6.02,  "unit": "bar",   "quality": "GOOD"},
    {"sensor_id": "…", "type": "RPM",         "value": 1488,  "unit": "rpm",   "quality": "GOOD"},
    {"sensor_id": "…", "type": "POWER",       "value": 22.7,  "unit": "kW",    "quality": "GOOD"}
  ]
}
```

| Field | Rules |
|---|---|
| `seq` | `floor(epoch_ms(ts) / interval_ms)`: monotonic per machine, and identical whenever the same period is regenerated or re-sent, so replays dedupe. The **duplicate key** is `(machine_id, seq)` in the stream-processor. In the local time-series store it is `(machine_id, sensor_type, ts)` (as built, M10), which a replay matches just as exactly |
| `ts` | Device time (event time). Windows use it, never enqueue time. Readings for an already-closed window (5 s grace) are counted as late and dropped. *The ±5 min enqueue-skew check is planned, not yet enforced (M9).* |
| `state` | `RUNNING · IDLE · STOPPED · FAULT · MAINTENANCE · OFFLINE` |
| `quality` | `GOOD · UNCERTAIN · BAD` (OPC UA-style) |
| Size | ~500–700 bytes JSON; gzip at batch level in gateway mode |

**Scenario labels are never included in telemetry.** The simulator writes ground truth (`scenario_id`, affected machine, onset time, expected detection) to a separate manifest, which the detector and agent evaluations use. Detectors therefore cannot "cheat".

### 2.1 Partitioning and consumer groups

| Setting | Value | Rationale |
|---|---|---|
| Namespace tier | Standard (dev), Standard / Premium (bench) | Standard: up to 32 partitions, 1 MB/s or 1,000 events/s ingress per TU |
| Partitions | 32 | Fixed at creation on Standard; enough parallelism for 5k msg/s |
| Partition key | `machine_id` | Keeps each machine's readings ordered, which windowing and seq dedup need |
| Throughput units | 2 (dev), auto-inflate to 10 (bench) | 5k msg/s × ~0.6 KB ≈ 3 MB/s and 5k events/s, so ≥ 5 TU |
| Retention | 7 days (Standard max) | Replay window; older replay comes from Capture |
| Capture | Every 5 min / 300 MB → ADLS Gen2, Parquet (Avro if Parquet is unavailable in region) | Historical archive |

| Consumer group | Consumer | Checkpointing |
|---|---|---|
| `adx-ingest` | ADX native Event Hubs data connection | Managed by ADX |
| `stream-processor` | `stream-processor` replicas | Blob checkpoint store, every N=500 events or 10 s per partition |
| `ts-sink` | time-series sink (local `TimeSeriesStore`; ADX ingests natively in Azure) | Blob checkpoint store, per batch |
| `replay` | Ad-hoc replay / backfill tool, streaming e2e test | Started from a timestamp |
| `$Default` | Unused (reserved for debugging) | — |

**Local emulator (M2):** 8 partitions; consumer groups `stream-processor`, `ts-sink`, `replay` (`deploy/local/eventhubs-config.json`). Checkpoints go to Azurite. The simulator sends with explicit partition ids, `machine_uuid mod partitions`, which gives the same per-machine affinity as a partition key while letting one batch per partition carry many machines. Both the emulator and one Standard throughput unit accept about 1,000 events/s; above that the sender is throttled with 10 s back-offs. Those stalls are long enough to look like machines going OFFLINE, so `fp-sim` paces itself (default 800 events/s, `--max-rate`).

**Gateway batching (as built, M10).** A gateway may put several machine messages in one event: the body is a JSON array of `com.factorypulse.telemetry.machine.v1` objects, with the same CloudEvents properties plus `fp_batch` (the member count). All members share the event's partition, so each machine still lands on one partition and keeps its order. The batch's `ce_id` is derived from its members (UUIDv5), so a resend carries the same id. Dedup still happens per member, on `(machine_id, seq)`. The stream-processor and ts-sink accept both forms, and a malformed batch is counted as invalid and skipped as a whole. ADX's data connection already reads `MULTIJSON`, which takes arrays. `fp-sim run --per-event N` turns batching on; the default of 1 keeps one message per event.

Why: 5,000 machines at 1 Hz would be 5,000 events/s, five times the emulator's limit. With 10 messages per event it is 500 events/s. Batching changes the event count, not the bytes. On Azure the 1 MB/s-per-TU ingress limit still applies (≈ 3 MB/s at 5k msg/s, so 3–4 TUs instead of 5). The M10 ingestion benchmark uses batching ([benchmarks](../benchmarks.md)).

### 2.2 Duplicate protection and replay

* **Stream processor:** keeps a per-machine high-watermark of `seq` (in memory, restored from `machine_state.last_seq` on partition claim). It drops `seq <= last_seq`. Because partition key = machine, one consumer owns each machine at any moment.
* **ADX:** raw ingestion is at-least-once; the `TelemetryDedup` materialized view deduplicates by `EventId` (doc 02 §8).
* **Anomalies:** `dedup_key` unique constraint in PostgreSQL plus `idempotencykey` on the event.
* **Transactional outbox:** anomaly rows and their `anomaly.detected` events are written in one transaction, and only for rows that were actually new (`INSERT … ON CONFLICT DO NOTHING RETURNING`). A crash between persisting and checkpointing therefore causes neither duplicate anomalies nor duplicate events. `machine_state` upserts only move forward (`WHERE last_seq <= EXCLUDED.last_seq`).
* **Replay:** (a) reset the `replay` consumer group to a timestamp within retention; (b) `fp-replay capture --from … --to …` re-publishes Capture Parquet to a `telemetry-replay` hub; (c) the simulator re-generates any scenario exactly from `(seed, scenario, start_time)`.

### 2.3 Event time and watermarks

Each partition has its own event-time watermark (the max `ts` seen), and silence is judged only for machines on that partition. A lagging partition therefore never makes its machines look OFFLINE. While a partition is quiet:

* **Live stream** (event time within 2 min of now): the watermark follows the wall clock, capped at now. This is what lets a gateway outage surface as OFFLINE after 30 s.
* **Replay / backfill** (event time far from now): the watermark waits for events. Wall-clock time spent between batches says nothing about event time here. M2 testing caught this: an earlier version flagged the whole fleet OFFLINE every 2.8 min of a fast replay.

## 3. Service Bus topology

| Entity | Kind | Sessions | Max delivery | TTL | Publishers → Subscribers |
|---|---|---|---|---|---|
| `anomalies` | topic | — | — | 1 d | stream-processor, functions (ADX scan) → sub `correlator` |
| `business-events` | topic | — | — | 7 d | api (outbox) → subs `correlator`, `notifications` |
| `agent-tasks` | queue | **yes**, `SessionId = incident_id` (or `run_id` for ad-hoc) | 3 | 1 h | correlator, api → agent-worker |
| `approval-events` | topic | — | — | 7 d | api (outbox) → subs `executor`, `notifications`, `agent-feedback` |
| `action-execution` | queue | yes, `SessionId = approval_request_id` | 5 | 1 d | api (on APPROVED) → action-executor |

* Duplicate detection is enabled on every entity (window 10 min), keyed on `MessageId = event id`.
* **Dead-lettering:** after max deliveries, or for schema-invalid messages (explicit dead-letter with `reason`/`description`). A Functions DLQ trigger records `dead_letter_events`, raises an alert, and offers re-submit through an admin API endpoint (audited).
* **Retries:** in-process retries for transient errors (exponential backoff with jitter, 3 attempts), then abandon so Service Bus re-delivers. Poison messages end up in the DLQ.
* Sessions give **ordered, single-consumer processing per incident**. This prevents two agent runs racing on the same incident.

**Zero-cost implementation (ADR-0007, M2):** a PostgreSQL-backed bus (`bus_messages`, `factorypulse.bus.postgres`) with the same semantics.

| Service Bus feature | Local equivalent |
|---|---|
| Topic → subscriptions | `publish()` to a topic writes one row per subscribed queue |
| Duplicate detection | `UNIQUE (queue, id)`, id = CloudEvent id |
| Sessions | per-`message_key` FIFO: only the oldest pending message of a key can be claimed (`FOR UPDATE SKIP LOCKED`), so a backing-off head blocks its own key only |
| Max delivery + DLQ | exponential back-off, then `DEAD`; poison messages (schema-invalid or `PoisonMessageError`) dead-letter at once |
| Peek-lock + complete | the handler runs inside the claiming transaction, so its DB effects happen exactly once per message |

M2 implemented `anomalies` → `correlator`, `incidents` and `agent-tasks`. M3 adds the rest of the vertical slice:

| Entity | Kind | Publishers → consumers (M3) |
|---|---|---|
| `agent-tasks` | queue | correlator (HIGH/CRITICAL incidents, one per 15-min bucket), api (`POST /agent-runs`, `/incidents/{id}/investigate`) → agent-worker |
| `action-execution` | queue | api (outbox, in the same transaction as the APPROVED decision) → action-executor. Key = `approval_request_id`; after max deliveries the dead-letter hook marks the request `EXECUTION_FAILED` |
| `approval-events` | topic | api, executor, `fp-demo` → *no subscribers yet* (M9: `notifications`; agent feedback not built) |
| `agent-events` | topic | agent-worker (`agent.run.completed.v1`) → *no subscribers yet* |
| `action-events` | topic | action-executor (`action.executed.v1`) → *no subscribers yet* (M9: `notifications`) |

M5 adds the business side:

| Entity | Kind | Publishers → consumers (M5) |
|---|---|---|
| `business-events` | topic (sub `business-rules`) | api and executor (outbox, in the same transaction as the change): `business.signal.v1` when an inspection is recorded, a supplier's status changes, stock moves or a purchase order is created/changes → correlator's business rules. Key = `factory:<id>` (or `supplier:<id>`), so one factory's signals are evaluated in order |

`com.factorypulse.business.signal.v1` (`BusinessSignal`): `kind` (`QUALITY_INSPECTION`, `SUPPLIER_STATUS`, `INVENTORY`, `PURCHASE_ORDER`), `entity_id`, `factory_id?`, `line_id?`, `occurred_at`. It carries no business data: the rules re-read the current state under the tenant's RLS context. The TTL is 1 d rather than the 7 d sketched above, and there is no `notifications` subscription yet (notifications moved to M9 with the alerting work).

M9 adds notifications, a production signal and dead-letter triage:

| Entity | Kind | Publishers → consumers (M9) |
|---|---|---|
| `notifications` | queue (sessions; 5 deliveries; 7 d TTL) | fed by subscriptions named `notifications` on `incidents`, `approval-events` and `action-events` (Service Bus `forward_to` the queue; locally `TOPICS` fan-out) → the `notifications` consumer in the correlator worker, which writes in-app notifications (doc 05 §2.8a). Not on `business-events` as first sketched: business findings become incidents, and those notify |
| `business-events` | topic | adds `business.signal.v1` with `kind = PRODUCTION_ORDER`, published when an order is updated, when an approved schedule change moves it, and when an ERP/MES `batch.completed` arrives (key `line:<id>`) → the schedule-adherence rule (PRODUCTION incidents, doc 06) |

`BusinessSignal.kind` now also takes `PRODUCTION_ORDER` (schema `schemas/business.signal.v1.json`, regenerated).

**Dead letters (M9).** The plan above put DLQ handling in a Functions trigger. As built: on the Postgres bus, dead letters stay in `bus_messages` (`status = DEAD`) and an org admin triages them on *System monitoring*: inspect the envelope, **replay** (back to `PENDING` with a fresh attempt budget, `replay_count` + 1) or **discard** (`DISCARDED`, kept for the record). Both are audited (`dead_letter.*`). `action-execution` dead letters are not replayed there, because the approval's retry re-checks the approval first. On Service Bus, triage is Service Bus Explorer, and the metric alert on `DeadletteredMessages` (servicebus module) raises it. There is no `dead_letter_events` table and no Functions trigger.

The web app's live updates do not use the bus: `GET /api/v1/stream` (SSE) polls the scoped tables (doc 05 §1), so every row a user sees has passed RLS and scope checks. A Service Bus adapter behind the same interface is deferred to M4, with the Terraform.

## 4. Control-plane event catalog

| Type | Producer | Key fields in `data` |
|---|---|---|
| `anomaly.detected.v1` | stream-processor, ADX scan | `anomaly_id, machine_id, line_id, detector, anomaly_type, severity, window_start, window_end, evidence{sensor_type, observed, baseline, threshold, zscore}` |
| `incident.opened.v1` / `incident.updated.v1` | correlator | `incident_id, factory_id, line_id, severity, anomaly_ids[], machine_ids[], summary` |
| `agent.task.requested.v1` | correlator, api | `task_id, incident_id?, agent_key, trigger, initiating_user_id?, question?, idempotency_key` |
| `agent.run.completed.v1` | agent-worker | `run_id, status, findings_summary, approval_request_ids[], tokens, cost_usd` |
| `approval.requested.v1` | api (outbox) | `approval_request_id, action_type, risk_level, scope_path, expires_at, proposed_by_agent_run_id?` |
| `approval.decided.v1` | api (outbox) | `approval_request_id, decision, decided_by_user_id, status_after` |
| `action.execute.v1` | api (outbox) | `approval_request_id, action_type, payload, idempotency_key` |
| `action.executed.v1` | action-executor | `approval_request_id, outcome, result_ref{type,id}, error?` |
| `supplier.disruption.v1` | api (ERP integration endpoint) | `supplier_id, disruption_type, expected_delay_days, affected_po_ids[]` |
| `inventory.shortage.v1` | api (inventory service) | `inventory_item_id, factory_id, available, safety_stock, projected_stockout_at` |
| `production.shortfall.v1` | scheduled rollup | `line_id, period, units_produced, units_target, attainment_pct` |

Example, `anomaly.detected.v1` (structured CloudEvent):

```json
{
  "specversion": "1.0",
  "id": "0193a6c5-0b2a-7f00-8c0e-1d2e3f4a5b6c",
  "source": "/factorypulse/stream-processor",
  "type": "com.factorypulse.anomaly.detected.v1",
  "time": "2026-12-08T14:03:30Z",
  "subject": "machines/6f1c…",
  "datacontenttype": "application/json",
  "dataschema": "https://schemas.factorypulse.dev/anomaly.detected.v1.json",
  "orgid": "a1b2…", "factoryid": "c3d4…",
  "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
  "idempotencykey": "anomaly:6f1c…:temp_rate_of_change:2026-12-08T14:03:20Z",
  "data": {
    "anomaly_id": "0193a6c5-…",
    "machine_id": "6f1c…", "line_id": "9e8d…",
    "detector": "temp_rate_of_change", "anomaly_type": "OVERHEATING", "severity": "HIGH",
    "window_start": "2026-12-08T14:03:20Z", "window_end": "2026-12-08T14:03:30Z",
    "evidence": {"sensor_type": "TEMPERATURE", "observed": 94.1, "baseline": 71.8,
                 "threshold": 88.0, "zscore": 6.2, "slope_per_min": 3.4}
  }
}
```

## 5. Detectors (stream-processor, v1)

| Detector | Signal | Default rule (overridable per machine model) |
|---|---|---|
| `threshold` | any sensor | 10 s mean outside the model's `[min_warn, max_warn]` → MEDIUM; outside `[min_crit, max_crit]` → HIGH |
| `temp_rate_of_change` | TEMPERATURE | slope over 60 s > `max_slope_per_min` → HIGH |
| `vibration_rms_zscore` | VIBRATION | z-score vs 1 h rolling baseline > 4 for 3 consecutive windows → HIGH |
| `ewma_drift` | VIBRATION, POWER | EWMA (α = 0.05) drifts > 15 % from baseline over 30 min → MEDIUM (gradual degradation) |
| `state_fault` | state / error_code | transition to `FAULT` or a critical error code → CRITICAL |
| `throughput_drop` | production_count | units/min < 60 % of line target for 5 min while `RUNNING` → MEDIUM |
| `silence` | message gap | no message for 30 s from a machine that should be `RUNNING` → HIGH (`OFFLINE`) |

Detector precision and recall are measured against the simulator's ground truth in CI (small profile, fixed seeds). Thresholds that regress fail the build.

**As implemented in M2** (`factorypulse.stream.processor`, defaults in `DetectorConfig`):

* All detectors run on **10 s event-time tumbling windows** per machine. Each raises at most one anomaly per *episode* (onset → 3 clean windows). Anomaly ids are `uuid5(org, dedup_key)` with `dedup_key = machine:detector:sensor:episode_start:severity`, so the same input always yields the same ids.
* `vibration_rms_zscore` is implemented as `zscore` against an **EWMA baseline** (α = 0.02) armed after a 5-minute warm-up, rather than a 1 h rolling window. It uses O(1) memory per machine and needs no history on restart.
* `temp_rate_of_change` fires only while the window mean is above nominal, so heating back up from an idle stop is not overheating.
* Thresholds come from each machine model's `operating_profile` envelopes; the stream processor loads them through the SECURITY DEFINER `worker_machine_registry()` and refreshes every 60 s.
* The measured escalation funnel (readings → anomalies → incidents, doc 01 §4) is in `docs/validation/M2.md`.
