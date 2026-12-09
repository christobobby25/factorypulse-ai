# 04 — Event Schemas and Messaging

Status: **Draft for review (Milestone 0)**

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
| `seq` | Monotonic per machine, starting at 1 for each simulator run id; the **duplicate key** is `(machine_id, seq)` |
| `ts` | Device time; must be within ±5 min of enqueue time, otherwise flagged `LATE`/`FUTURE` and excluded from windows |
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
| `replay` | Ad-hoc replay / backfill tool | Started from a timestamp |
| `$Default` | Unused (reserved for debugging) | — |

### 2.2 Duplicate protection and replay

* **Stream processor:** keeps a per-machine high-watermark of `seq` (in memory, restored from `machine_state.last_seq` on partition claim). It drops `seq <= last_seq`. Because partition key = machine, one consumer owns each machine at any moment.
* **ADX:** raw ingestion is at-least-once; the `TelemetryDedup` materialized view deduplicates by `EventId` (doc 02 §8).
* **Anomalies:** `dedup_key` unique constraint in PostgreSQL plus `idempotencykey` on the event.
* **Replay:** (a) reset the `replay` consumer group to a timestamp within retention; (b) `fp-replay capture --from … --to …` re-publishes Capture Parquet to a `telemetry-replay` hub; (c) the simulator re-generates any scenario exactly from `(seed, scenario, start_time)`.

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
