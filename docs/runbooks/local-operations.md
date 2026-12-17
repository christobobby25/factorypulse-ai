# Runbook: local operations

**Audience:** anyone running FactoryPulse on a laptop: for development, a demo, or the benchmarks.
**Stack:** `docker compose up -d --build` (doc 01 §8). The web app is on <http://localhost:8080>, the API on
<http://localhost:8000/api/v1/docs> and traces on <http://localhost:18888> (Aspire dashboard).

## 1. Start, stop, check

| Task | Command |
|---|---|
| Start everything | `docker compose up -d --build` (first run: then `make stack-seed`) |
| Is it healthy? | `docker compose ps` (every service `running`/`healthy`, `migrate` exited 0), then **System monitoring** in the web app: every worker has a heartbeat under 60 s old |
| Logs | `make logs`, or `docker compose logs -f stream-processor` for one service |
| Stop, keep data | `make down` |
| Stop and delete all data | `docker compose down -v` (the `pgdata` and `devstate` volumes go; the next start re-migrates, then `make stack-seed`) |

## 2. Reset demo state before a demo

Incidents, approvals and work orders pile up while you try things. To get back to a clean, seeded state:

```bash
make demo-reset   # stop the workers, wipe tenant data and reseed the small profile, start the workers (local/dev only)
make demo         # one fresh overheating incident on the demo line, about 2 s
```

`fp-seed --reset` refuses to run outside `local`, `test` and `dev`. The workers are stopped first so that nothing
writes into the database while it is reseeded: a simulator run still streaming would otherwise recreate machine
state on the demo line, and `make demo` would then refuse to run there for 13 minutes (it back-dates its readings).

`make demo` needs the demo line quiet: if a simulator run covers the Joliet plant (JOL01), stop it first or run it
on the Lansing plant. The walkthrough recording (`make walkthrough`, [demo script](../demo-script.md)) does this reset itself.

## 3. The benchmark database

The large profile lives in a separate database, `factorypulse_bench`, so the demo data is never touched.

| Task | Command |
|---|---|
| Build it (once, about 25 min and 26 GB of Docker disk once load runs are added) | `make bench-db` |
| Point the stack at it | `make bench-up` |
| Point the stack back at the demo DB | `make bench-down` (always do this after benchmarking) |
| Remove it | `docker compose exec postgres psql -U fp_owner -d postgres -c "DROP DATABASE factorypulse_bench"` |

Before a long load run (`make bench-load`, 15–45 min) on a laptop: **plug in and keep the lid open**. macOS sleep
stops the simulators' clock and, on battery with the lid closed, crashes the Event Hubs emulator on wake;
`bench/load.sh` runs itself under `caffeinate`, which prevents idle sleep but not lid-close sleep on battery
([benchmarks §9](../benchmarks.md)). If a run shows a sudden, constant lag jump, check `pmset -g log | grep -E
"Sleep|Wake"` before suspecting the pipeline.

## 4. Event Hubs emulator problems

| Symptom | Fix |
|---|---|
| Workers log connection errors right after `up` | The emulator takes about 20 s to become ready. Wait; the workers retry |
| `eventhubs` exited (for example code 133 after the laptop slept) | `docker compose up -d azurite eventhubs`, then `docker compose restart stream-processor ts-sink sim-runner`. Checkpoints are in Azurite, so the consumers resume where they stopped; readings sent while it was down are lost |
| Telemetry is stale on System monitoring but nothing is failing | Nothing is sending. Start a run from **Administration → Simulator**, or `make sim` |
| Sends fail with `quota exceeded` / throttling at high rates | The emulator takes about 1 MB/s. Use gateway batching (`fp-sim run --per-event 10`) above about 1,000 msg/s |

## 5. Database

| Task | Command |
|---|---|
| psql as the owner | `docker compose exec postgres psql -U fp_owner -d factorypulse` |
| Current migration | `cd backend && uv run alembic current` |
| Apply migrations | `make migrate` (the `migrate` container also runs them on every `up`) |
| Undo the last migration | `cd backend && uv run alembic downgrade -1` (local only: see [deploy and roll back §3](deploy-and-rollback.md#3-roll-back) for environments) |
| Verify an organization's audit chain | **Administration → Audit log → Verify hash chain** |

The API and workers connect as `fp_app` and `fp_worker`, which are subject to row-level security; only migrations
and the seed run as the owner. A query that returns nothing as `fp_app` usually just lacks the tenant setting
(`SET app.org_id = '<uuid>'`).
