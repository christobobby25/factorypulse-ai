#!/usr/bin/env bash
# Ingestion + detection + agent latency run (M10), against the benchmark stack (make bench-up).
#
# SHARDS simulator processes each drive every SHARDS-th machine of the large fleet in real time at 1 reading per
# machine per second (5,000 machines = 5,000 msg/s), with the `mixed` fault scenario and gateway batching
# (PER_EVENT machine messages per Event Hubs event). fp-bench samples the pipeline while they run, then scores
# detection latency against each shard's ground truth and agent latency for the incidents raised.
#
#   bench/load.sh                        # defaults: 6 shards, 45 minutes, 10 messages per event
#   SHARDS=4 DURATION=900 bench/load.sh
#   ACTIVE=3 bench/load.sh               # only the first 3 of 6 shards: half the fleet, 2,500 msg/s
set -euo pipefail

# Keep the host awake for the whole run: the simulators pace with a monotonic clock that stops while macOS
# sleeps, so an idle sleep shifts every later message behind wall time (it cost the first M10 run 559 s).
if [[ -z "${FP_CAFFEINATED:-}" ]] && command -v caffeinate >/dev/null; then
  FP_CAFFEINATED=1 exec caffeinate -dimsu "$0" "$@"
fi

SHARDS=${SHARDS:-6}
ACTIVE=${ACTIVE:-$SHARDS}
DURATION=${DURATION:-2700}
PER_EVENT=${PER_EVENT:-10}
SCENARIO=${SCENARIO:-mixed}
STAMP=$(date -u +%Y-%m-%d)
ROOT=$(cd "$(dirname "$0")/.." && pwd)
OUT=${OUT:-"$ROOT/bench/results/$STAMP-load"}
mkdir -p "$OUT"

export FP_DATABASE_URL=postgresql+psycopg://fp_app_login:fp_app_dev@localhost:5432/factorypulse_bench
export FP_DATABASE_OWNER_URL=postgresql+psycopg://fp_owner:fp_owner_dev@localhost:5432/factorypulse_bench
export FP_WORKER_DATABASE_URL=postgresql+psycopg://fp_worker_login:fp_worker_dev@localhost:5432/factorypulse_bench
export FP_DEV_STATE_DIR=.dev/bench

cd "$ROOT/backend"
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "load run from $START: $ACTIVE of $SHARDS shards, ${DURATION}s, $PER_EVENT messages per event, scenario $SCENARIO"
# Each shard sends at most 1000/SHARDS events/s, so together they stay inside the emulator's ~1000 events/s.
RATE=$(( 950 / SHARDS ))
pids=()
for i in $(seq 0 $(( ACTIVE - 1 ))); do
  uv run fp-sim run --scenario "$SCENARIO" --shard "$i/$SHARDS" --duration "$DURATION" --start "$START" \
    --interval 1 --speed 1 --per-event "$PER_EVENT" --max-rate "$RATE" --seed $(( 100 + i )) \
    --ground-truth "$OUT/ground-truth-$i.json" > "$OUT/sim-$i.log" 2>&1 &
  pids+=($!)
done
uv run fp-bench watch --duration "$DURATION" --every 5 --out "$OUT/watch.json" | tee "$OUT/watch.log"
for pid in "${pids[@]}"; do wait "$pid"; done
# When the simulators stop, the whole fleet goes silent and is (correctly) flagged OFFLINE ~30 s later: agent
# latency counts only the incidents raised while the load was running.
END=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "simulators finished; waiting 120 s for the pipeline and the agents to drain"
sleep 120
uv run fp-bench detection --ground-truth "$OUT"/ground-truth-*.json --out "$OUT/detection.json"
uv run fp-bench agents --since "$START" --until "$END" --out "$OUT/agents.json"
tail -n 3 "$OUT"/sim-*.log
