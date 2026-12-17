# Benchmarks (local)

Milestone 10. Every number here was measured on one laptop running the local stack (no Azure, ADR-0007). They show what this code does on known hardware. They are not Azure capacity figures; §8 explains how they map to the Azure design. Raw results are in `bench/results/` (JSON, with the environment of each run). `fp-bench` and `bench/` hold the tools.

## 1. Hardware and setup

| | |
|---|---|
| Machine | Apple M4 Pro (10 performance + 4 efficiency cores), 24 GB RAM, macOS 15.5 |
| Docker | Docker Desktop 29.8, Linux VM with 14 CPUs and 7.7 GB of memory |
| Database | PostgreSQL 16 (alpine image) in that VM, on the laptop's SSD |
| Python | 3.12; one process per service, as in Azure Container Apps |

* **Data:** a separate database, `factorypulse_bench`, with the **large** seed profile: 3 tenant organizations, 50 factories, 500 lines, **5,000 machines, 25,000 sensors**, and 81 demo identities. The demo database is not touched. `make bench-db` builds it; `make bench-up` and `make bench-down` switch the container stack to it and back (`bench/compose.bench.yml`).
* **Services:** the same images as `docker compose up`. One replica of each service unless a section says otherwise: the API is one Uvicorn process, and the stream-processor and ts-sink are one process each.
* **Postgres settings:** stock settings (`shared_buffers` 128 MB, `max_wal_size` 1 GB) for §2 and the first query runs. The benchmark overlay then applies write-heavy settings: `shared_buffers` 1 GB, `max_wal_size` 8 GB, `checkpoint_timeout` 15 min, `wal_compression` lz4 and `wal_buffers` 64 MB. On Azure these are Flexible Server parameters. Each section says which settings it ran with.

## 2. History backfill: 51 million readings

`fp-sim backfill --hours 17 --interval 30` generates 17 hours of telemetry for the whole fleet with the live simulator's physics and random streams. It loads them with `COPY` from 12 worker processes into `ts_readings`, plus the complete minute rollups (`ts_minute`) and ingest counters (`ts_ingest_minute`). A test checks that backfilled rows equal what the live engine produces for the same seed, window and interval, however the fleet is split across workers.

| | Result (stock Postgres) |
|---|---|
| Readings | **50,974,347** (25,000 sensors × 2,040 ticks, less 0.05 % BAD-quality readings, which are not stored) |
| Minute rollup rows | 25,499,996 |
| Time | **19 min 45 s: 43,000 readings/s** |
| Generator CPU | 14 % of the laptop: the database's writes are the limit, not generation |
| Size | `ts_readings` 5.1 GB of data + 9.5 GB of indexes (two B-trees); `ts_minute` 3.0 + 2.3 GB |

Late in the load, Postgres sessions waited on `DataFileRead`: the B-trees no longer fit in 128 MB of shared buffers, so every insert read index pages from disk. That pointed at the index layout (§4.3).

## 3. Time-series queries

`fp-bench queries` runs the store's real queries the way the API runs them: app role, RLS on, tenant context set. Each iteration picks a random machine or line from all 5,000 / 500 (fixed seed), so the numbers include index lookups across the whole table, not one hot series. 200 iterations per case, after 5 warm-up iterations.

The final run (`2026-12-17-queries-cold.json`, repeated in `-warm.json` within ±10 %) used the final schema (0010, 0011) and the write-heavy settings, with every window ending at the backfill's end (`--end 2026-12-14T19:34Z`), where every machine has 17 hours of history. By then the load runs had added 97.5M live readings, so `ts_readings` was **148M rows: 15 GB of data and 11 GB of indexes**, against about 5 GB of page cache in the Docker VM. The queried history was three days old and not cached. The first column is the first run (12-14, stock settings, M9 schema), taken right after the backfill, when the same last hour was still in cache.

| Case (what the API serves) | First run p50, recent data | **Final p50** | **p95** | **p99** |
|---|---|---|---|---|
| `series_raw_1h_10s`: machine chart, 1 h, raw readings | 2.4 ms | **16.9 ms** | 28.4 ms | 31.3 ms |
| `series_raw_6h_30s`: 6 h, raw | 6.3 ms | **91.7 ms** | 119.5 ms | 138.3 ms |
| `series_rollup_24h_5m`: 24 h from minute rollups | 156 ms | **152 ms** | 187 ms | 198 ms |
| `series_rollup_all_1h`: all 17 h, hourly bins | 157 ms | **116 ms** | 196 ms | 202 ms |
| `line_health_1h`: one line's 10 machines × 5 sensors | 84 ms | **25.6 ms** | 82.0 ms | 90.8 ms |
| `line_health_24h` | 1,025 ms | **1,141 ms** | 1,597 ms | 1,684 ms |
| `org_rate_1h`: the M9 System monitoring query (sums `ts_minute`) | 720 ms | **492 ms** | 532 ms | 565 ms |
| `org_ingest_24h`: its replacement (`ts_ingest_minute`, 0010) | — | **0.94 ms** | 1.8 ms | 2.5 ms |

**What decides these numbers is heap locality, not the plans.** Every case uses an index scan on its key, `(machine_id, sensor_type, ts)` or `(machine_id, sensor_type, minute)`. With `EXPLAIN (ANALYZE, BUFFERS)`, one series-hour reads **123 heap pages** for 119 rows: the rows of one series are spread across pages written by every other machine at the same time. Uncached, that is 23 ms; cached, the same query takes **0.8 ms**. So the raw charts behave in two ways. Recent data, which the live pipeline has just written and is in cache, comes back in 1–3 ms. Older history comes from disk, at roughly 0.2 ms per page.

An experiment showed how much the layout matters. Re-ordering `ts_minute` by its key (`CLUSTER`) made `series_rollup_24h_5m` **48× faster (3.2 ms)** and `line_health_24h` **25× faster (41 ms)**. But the table then loses its time order, which made the organization-wide scan (`org_rate_1h`) twice as slow, and a `CLUSTER` cannot run on a live table. The table was put back in time order before the final run. The production answer on Postgres is daily partitions, with closed days compacted in key order (`pg_repack`, or a copy into a key-ordered partition). That was not built: in tier C the time series live in ADX, whose extents are time-partitioned and compressed by column (§8). `org_rate_1h` itself is retired: System monitoring now reads the ingest counters (0.94 ms, §9).

## 4. Ingestion at 5,000 messages per second

5,000 machines × 1 message per second = 5,000 msg/s, about 25,000 readings/s and 3 MB/s of JSON.

### 4.1 The Event Hubs emulator accepts about 1 MB/s

The first attempt drove the whole fleet in real time through the emulator: 6 simulator processes, 10 machine messages per event (gateway batching, doc 04), each paced well under the emulator's 1,000 events/s. The emulator still throttled the senders (10 s back-offs; 593–693 msg/s per shard instead of 833). The consumers fell behind: processor lag grew to 100 s. Machines more than 30 s behind were flagged OFFLINE, giving 75,651 false anomalies, a 65,000-message correlator backlog and agent runs for incidents that never happened. Kept in `bench/results/2026-12-14-load-trial-5k/`.

Measured on their own:

* **The generator is not the limit:** one shard generates 32,000 msg/s (JSON to `/dev/null`).
* **The emulator is:** unpaced, it accepted 405 msg/s on average from one sender with 10 messages per event. With 50 per event it was slower still, so it limits bytes, not events: about 1 MB/s, the same as one Azure throughput unit.

So 5,000 msg/s cannot pass through the emulator, whatever the batching. The question splits in two:

* §4.2: can the platform's consumers process 5,000 msg/s? Measured without the emulator, using the services' own batch handlers.
* §4.4: does the whole pipeline hold steady end to end at the highest rate the emulator carries? That run also gives the detection (§5) and agent (§7) latencies.

### 4.2 Consumer capacity

`fp-bench consumers` feeds `StreamProcessorService.on_batch` and `TimeSeriesSinkService.on_batch` (parsing, detection, persistence, time-series writes, the code the services run) with the events the gateway sends: 10 messages per event, 8 partitions by machine, in batches of the size each consumer asks Event Hubs for (500 and 1,000 events). Each replica is a process owning every *n*-th partition, as Event Hubs load balancing assigns them. Events are generated before the clock starts. The consumers drain them as a backlog, which is the capacity question: can they keep up with 5,000 msg/s? Both roles run at the same time, as in production, on the final schema and code (migrations 0010 and 0011) with the write-heavy Postgres settings. Each configuration ran 3 times with 60 s of fleet telemetry (300,000 messages); the table shows the median.

| Replicas (each role) | stream-processor | ts-sink |
|---|---|---|
| 1 | **13,649 msg/s** (68k readings/s) | **6,434 msg/s** (32k readings/s) |
| 2 | 20,188 msg/s | 8,181 msg/s |

The stream-processor clears the target 2.7× on one replica. The ts-sink clears it with one replica and scales with a second. Runs varied by about ±10 %.

### 4.3 What it took: the ts-sink and Postgres

The first capacity runs (stock Postgres, the M9 schema) showed the ts-sink **not scaling at all**:

| ts-sink, M9 schema | 1 replica | 2 replicas | 4 replicas |
|---|---|---|---|
| stock Postgres | 5,142 | 4,575 | 2,467 msg/s |

More replicas made it slower. Sampling `pg_stat_activity` during a run showed the sessions on CPU and on `LWLock:WALWrite` (WAL flushes), with little data-file I/O. Every reading went into **two B-trees on almost the same keys**: the key `(machine_id, sensor_type, seq)` and the time index `(machine_id, sensor_type, ts)`. Both were written at random positions across 25,000 series, which means full-page images in the WAL.

* **Write-heavy settings** alone (bigger WAL, fewer checkpoints) gave a median of 5,225 msg/s for one replica. No measurable change at one replica, but they keep checkpoints from dominating longer runs, so they stay.
* **One B-tree (migration 0011):** the key became `(machine_id, sensor_type, ts)` and the second index was dropped. A replayed message has the same `ts`, so duplicates are still rejected. One replica, sink only: **6,764 / 6,986 / 7,194 msg/s** (median +34 %). Two replicas: **11,009 / 9,706 msg/s**, so replicas scale again. The index for 51M readings shrank from 9.5 GB to 3.5 GB (part of that is the rebuild's compaction).

*(The sink-only ablation runs above were recorded from the console; their JSON was overwritten by later runs. The final matrix in §4.2 is in `bench/results/2026-12-14-consumers-final-*.json`.)*

The same runs found a **deadlock in the ingest counters** added earlier in M10 (migration 0010). Every sink batch added to one row per organization and minute, so concurrent partitions queued on that row, and two batches covering two organizations in opposite order deadlocked. Fixed before 0010 was ever released: 16 shards per organization and minute, and a fixed lock order.

### 4.4 End to end through the emulator

`bench/load.sh` with `ACTIVE=3`: 3 simulator processes, each driving a sixth of the fleet (834 machines) in real time, with 1 message per machine per second, 10 messages per event, and the `mixed` fault scenario. That is **2,500 msg/s (12,500 readings/s)** through the emulator, half the target and about what its ~1 MB/s carries without throttling. All services were running: stream-processor, ts-sink, correlator, agent-worker, executor and MCP server, one replica each. `fp-bench watch` sampled every 5 s.

| Over 25.8 min of steady load (223 samples) | p50 | p95 | max |
|---|---|---|---|
| Rows written by the ts-sink | 12,507 rows/s | 13,631 rows/s | 17,657 rows/s |
| Sink lag (now − newest stored reading) | 2.0 s | 2.4 s | 2.5 s |
| Processor lag, median machine (now − `machine_state.observed_at`) | 2.3 s | 2.7 s | 3.2 s |
| Processor lag, 95th-percentile machine | 2.6 s | 12.1 s | 15.0 s |

The senders were never throttled, and lag did not grow: the pipeline kept pace for the whole window. Most of the ~2 s is the gateway's 1 s linger plus the consumers' batch wait. The occasional 12–15 s on the slowest machines was not traced. It is short-lived (median-machine lag never passed 3.2 s), which is consistent with one partition's batch waiting on a slow write, but that is unconfirmed.

**Two runs were cut short by the laptop going to sleep.** The first (`2026-12-14-load-1-slept`) lost 9 minutes to idle sleep (§9). The second (`2026-12-14-load-2-lid`) ran under `caffeinate`, but closing the lid on battery forces sleep anyway: 26.9 minutes in, the Event Hubs emulator crashed on wake. The numbers above cover only the window before that, from 60 s (start-up) to 1,610 s. Detection was scored with the run length capped at 1,600 s (`valid-1600s/`), so the faults scheduled later are not counted.

**False positives: none.** All 24 anomalies in the window were on machines that had a fault injected. There were no THROUGHPUT_DROP anomalies; the first run had 126 before the lagging-gateway fix (§9). When the emulator died, no machine was flagged OFFLINE either: the per-partition watermark stops when the whole partition goes quiet, as designed.

## 5. Detection latency

From the fault's onset in the simulator (ground truth) to the anomaly row in Postgres, for the 9 faults in the valid window of §4.4 (3 shards × 3 fault types):

| Fault | Onset → detected (per shard) | Of which pipeline* |
|---|---|---|
| Overheating | 57.8 / 68.0 / 57.5 s | 1.0–1.2 s |
| Abnormal vibration | 17.7 / 7.9 / 7.7 s | 1.1–1.2 s |
| Gradual degradation | 1,067 / 1,048 / 1,087 s | 1.0–1.1 s |
| Sudden failure (separate 15 min run) | 2.7 / 2.7 / 2.4 s | 0.03–0.06 s |

Sudden failure ran on its own (`2026-12-17-load-sudden`: same 3 shards, 2,500 msg/s, scenario `sudden_failure`, 15 min), because the cut-short run ended before its onset. A FAULT is raised on the first message that reports it, so onset → detected is the gateway's 1 s linger, Event Hubs, and the consumer's batch.

\* Pipeline: Event Hubs enqueue time of the reading that triggered the anomaly → `detected_at`. All 24 anomalies in the window: **p50 1.06 s, p95 1.27 s, max 1.33 s**.

**9 of 9 detected in the mixed run, plus 3 of 3 sudden failures: 12 of 12, with no false positives while the load ran.** Almost all of onset → detected is physics, not platform:

* an overheating machine needs about a minute for its temperature to cross the threshold;
* vibration is confirmed by consecutive 10 s windows over the z-score threshold, which takes 1–2 windows;
* degradation is a slow drift by design (wear builds over 90 minutes). The drift detector raises it once the fast/slow EWMA gap is significant, about 17–18 minutes in.

The platform's own share is about 1 s. For comparison, the deterministic simulator evaluation (`fp-sim evaluate --scenario mixed --duration 2400`, seeds 3/5/8, no I/O) runs the same detectors in-process: overheating 60 s, vibration 10 s, degradation 1,030–1,060 s, sudden failure 0 s, with recall and precision 1.0. Live onset → detected is those delays plus about 1 s; the small differences come from where an onset falls inside a 10 s window and from each shard's random streams.

## 6. API under 100 concurrent users (Locust)

`make bench-locust`: 100 users (ramp 10/s), 5 minutes, against one Uvicorn API process on the benchmark DB.
* **Users:** each signs in as a different seeded operations identity: plant, maintenance and production managers, technicians, analysts, org admins, across the 3 organizations.
* **Behaviour:** like the web app, with 1–3 s think time: the dashboard, machine state, a machine's 1 h and 24 h charts, line health, the machine page, incidents, approvals, the notification poll and production metrics.
* **Telemetry windows** end at the backfill's end (`FP_BENCH_END`), so every chart has data.
* **Results:** `bench/results/2026-12-17-locust_stats.csv` and `.html`.

| Request (count) | p50 | p95 | p99 |
|---|---|---|---|
| **All requests (14,806, 0 failures)** | **15 ms** | **170 ms** | **360 ms** |
| `GET /dashboards/summary` (2,015) | 28 ms | 66 ms | 100 ms |
| `GET /machine-states` (2,014) | 10 ms | 22 ms | 65 ms |
| `GET /machines/{id}/telemetry` 1 h, 10 s (2,644) | 24 ms | 100 ms | 200 ms |
| `GET /machines/{id}/telemetry` 24 h, 5 min (1,378) | 170 ms | 620 ms | 1,200 ms |
| `GET /lines/{id}/health` 1 h (1,250) | 38 ms | 150 ms | 250 ms |
| `GET /incidents` (1,285) | 7 ms | 19 ms | 61 ms |
| `GET /notifications` (1,985) | 7 ms | 19 ms | 57 ms |
| `GET /production-metrics/summary` (665) | 8 ms | 18 ms | 42 ms |
| `GET /approvals` (629) / `GET /machines/{id}` (641) | 7 ms | 15–17 ms | 40–55 ms |

**49 requests/s with no errors and no `429`s.** At 1–3 s of think time, 100 users ask for about 50 requests/s, so this measures latency at the target concurrency. It does not find the API's ceiling. Operational reads stay under 20 ms at p95. The tail comes from the telemetry charts, for the reason given in §3: the 24-hour chart reads about 1,400 minute-rollup pages that are not in cache. Before M10's fixes (§9), this mix would have included a 2.1 s organization dashboard; System monitoring (130 s) is not in the mix. The first request of each user, `GET /machines` (100 calls), had a single 849 ms outlier while 100 sign-ins ran at once.

## 7. Agent latency

Every incident opened during the valid window of §4.4 (6 HIGH incidents, each starting a run; 3 MEDIUM incidents, which by design do not start runs), measured from the database (`fp-bench agents`). The model is the scripted model the dev stack uses (ADR-0007: no paid LLM), so **run time is the platform's orchestration, tools and persistence, without model latency**. With a real model, add the model's latency to each of the 3 calls per run.

| | p50 | p95 / max |
|---|---|---|
| Incident → agent run queued | 0.21 s | 10.3 s |
| Queue wait | 0.41 s | 1.8 s |
| Run duration (6 steps, 3 model calls, 1 specialist) | 1.43 s | 2.9 s |
| **Incident → maintenance proposal awaiting approval** | **2.9 s** | **13.0 s** |
| Tool call (60 calls) | 11 ms | 1,349 ms |

All 6 runs SUCCEEDED. The slow tool is `get_machine_history` (p50 1,079 ms here, 21 ms in the run below). It reads 24 hours of minute rollups for one machine, the uncached-history case of §3, while the ts-sink was writing 12,500 rows/s. The single 10 s time-to-queue was not traced; the other 5 were under 0.5 s. The first run (`2026-12-14-load-1-slept`, before the sleep) gave the same shape: 9 runs, all SUCCEEDED, run duration p50 1.44 s.

**Sudden failures** (`2026-12-17-load-sudden`, during the load). There were 3 CRITICAL incidents and 3 runs, all SUCCEEDED. Each run proposed a P1 work order *and* a machine shutdown, which made 5 approval requests:

| | p50 | max |
|---|---|---|
| Incident → run queued | 0.15 s | 0.17 s |
| Queue wait | 0.44 s | 0.63 s |
| Run duration | 0.46 s | 0.49 s |
| **Incident → proposals awaiting approval** | **0.94 s** | **0.99 s** |
| Tool call (32 calls) | 8 ms | 263 ms |

So from a machine faulting to its shutdown proposal waiting for a human, the platform took **under 4 s**: 2.4–2.7 s to detect (§5) plus under 1 s for the agent.

**After a load run ends**, the simulators stop, the whole fleet goes silent, and 30 s later every machine is flagged OFFLINE (2,498 anomalies and 50 HIGH incidents at 17:42:35). That is correct behaviour for a gateway that stops reporting. The agent runs it started are excluded above (`fp-bench agents --until <run end>`, which `bench/load.sh` now passes). Among those 50 runs, 2 ended BUDGET_EXCEEDED: the organization's daily agent budget stopped them, as designed (doc 06).

## 8. What these numbers mean for Azure

Nothing here ran on Azure (ADR-0007), so these are sizing decisions derived from the measurements, not measured Azure figures. Doc 07 records the resulting decisions.

* **Event Hubs: Standard, not Premium.** 5,000 msg/s is about 3 MB/s, at roughly 600 bytes per machine message. A Standard throughput unit takes in 1 MB/s or 1,000 events/s and sends out 2 MB/s. Gateway batching (10 messages per event) brings the event rate down to 500/s, so bytes are what count:
  * ingress needs 3 TU;
  * egress needs 3 TU, because two consumer groups (the stream-processor, plus the ts-sink or the ADX data connection) each read 3 MB/s; Capture does not count toward egress.
  
  Production therefore starts at **4 TU with auto-inflate to 10**, on the 32 partitions doc 07 already plans. §4.1 showed the throttling-and-backlog failure mode, and auto-inflate gives headroom above it. Premium's 1 PU costs several times what 4 TU do and is needed only for its isolation or private-link features. Without gateway batching, 5,000 events/s would need 5 TU for the event rate alone, so batching stays part of the gateway contract (doc 04).
* **Stream-processor:** one process handled 13,600 msg/s on one laptop core while the ts-sink ran beside it (§4.2). A Container Apps vCPU is slower than an M4 Pro performance core, so plan for **2 replicas** at 5,000 msg/s (also for availability). Scale on partition lag (KEDA Event Hubs scaler), up to the partition count.
* **Time-series store:** in production the store is ADX, which ingests from its own consumer group (no ts-sink). The Postgres store's numbers (§3, §4.3) explain that choice. On a row store, raw-reading scans pay for heap locality: one series' hour is spread over about 1,000 pages. It took a full re-cluster to make the 24-hour line health query 23× faster, and keeping that order needs time partitions plus compaction, which ADX extents do natively. If a tier keeps time series in Postgres (tier B, small fleets), give Flexible Server the §1 write-heavy parameters, use the single-key layout (0011), and run **2 ts-sink replicas** (≈8,000–10,000 msg/s measured locally).
* **ADX sizing stays a staging measurement.** 3 MB/s is about 260 GB of raw JSON a day. The planned `Standard_E2ads_v5 × 2` remains the starting point, to be confirmed by the time-boxed staging run that doc 07 budgets. This laptop cannot measure ADX (Kustainer is x86-only and not representative).
* **API and Postgres (operations data):** §6 measures the API with 100 concurrent users on one Uvicorn process against the large profile. The two hot spots it would have hit (§9) were query-plan problems, not capacity, and are fixed. Two API replicas on General Purpose D2ds_v5, as doc 07 plans, keep the same per-request work with room for failover.

## 9. Fixed during M10

| Found by | Problem | Fix | Effect |
|---|---|---|---|
| API timing on the large profile | System Monitoring summed `ts_minute` for a whole organization (12M rows for 24 h) | `ts_ingest_minute` counters (migration 0010) | `/system/metrics/summary?hours=24`: **130 s → 8 ms** |
| Slow-statement log + `auto_explain` | Dashboard production rollups: the planner estimated RLS-filtered `factories` at one row and paired every factory with every metric row (5.97M rows filtered) | Join metrics to a `MATERIALIZED` line → factory lookup | Organization dashboard: **2.1 s → 0.11 s**; production summary 12 ms |
| Consumer capacity runs | Two B-trees per reading: WAL-bound, replicas made the sink slower | One key on `(machine_id, sensor_type, ts)` (migration 0011) | +34 % per replica; 2 replicas ≈ 10,000 msg/s |
| Consumer capacity runs | Ingest counter hot row and deadlock | 16 shards, sorted lock order | No deadlocks; no queueing on one row |
| Load trial | 5,000 machines' events exceed the emulator's 1,000 events/s | Gateway batching (`--per-event`, doc 04) | 500 events/s for 5,000 msg/s; bytes still cap the emulator (§4.1) |
| First end-to-end run | A reading from a lagging gateway reopened a production window that was already closed. The window was counted twice, the second time nearly empty, which looked like a throughput drop: 126 false THROUGHPUT_DROP anomalies and 64 incidents in the first minutes | Each machine remembers the end of its last closed window; older readings count as late | New unit test (half the fleet 8 s late: no drop raised); simulator evaluation still recall 1.0 / precision 1.0 |
| First end-to-end run | The laptop went into idle sleep for 9 min. The simulators pace with a monotonic clock, which stops during sleep, so from then on every message was sent 559 s late. That looked like a 559 s detection delay | `bench/load.sh` runs under `caffeinate`; the ground-truth manifest records the run length, and faults scheduled after the end are not scored | Run repeated (§4.4) |

## 10. Reproduce

```bash
make bench-db                    # ~20 min: large profile + 51M readings (stock settings)
make bench-up                    # switch the container stack to the benchmark DB (write-heavy settings)
make bench-queries END=<backfill end>   # §3: windows that end inside the backfill
cd backend && FP_DATABASE_URL=... uv run fp-bench consumers --replicas 1 --ticks 60 --start <fresh window>   # §4.2
ACTIVE=3 DURATION=2400 make bench-load   # §4.4, §5, §7 (40 min; keep the laptop plugged in and the lid open)
SCENARIO=sudden_failure ACTIVE=3 DURATION=900 make bench-load   # §5 sudden failure (15 min)
FP_BENCH_END=<backfill end> make bench-locust   # §6 (5 min, 100 users)
make bench-down                  # back to the demo DB
```

Between load runs, `bench/reset-ops.sql` removes the incidents, anomalies, agent runs and messages a run created (benchmark DB only; it refuses any other database).
