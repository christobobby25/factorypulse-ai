"""Ingestion and detection benchmark (M10): sample the pipeline while ``fp-sim run`` drives it, then score
detection latency against the scenario's ground truth.

The sampler only reads cheap signals, so it does not load the database it measures:

* **sink rate**: inserts into ``ts_readings`` from ``pg_stat_user_tables`` (the ts-sink's committed rows);
* **sink lag**: wall clock minus the newest stored reading's event time (the simulator runs in real time, so
  event time is send time);
* **processor lag**: wall clock minus each machine's ``machine_state.observed_at`` (p50 / p95 over the machines
  that reported in the run), i.e. how far behind the stream-processor's view of the fleet is.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from factorypulse.bench.queries import percentile


@dataclass
class Sample:
    at: str
    elapsed_s: float
    sink_rows_per_s: float
    sink_lag_s: float | None
    processor_lag_p50_s: float | None
    processor_lag_p95_s: float | None
    machines_reporting: int


@dataclass
class IngestRun:
    started_at: str
    samples: list[Sample] = field(default_factory=list)


def watch(dsn: str, duration_s: float, every_s: float = 5.0) -> IngestRun:
    run = IngestRun(started_at=datetime.now(UTC).isoformat())
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET stats_fetch_consistency = none")
        start_wall = time.monotonic()
        start_ts = datetime.now(UTC)
        prev_rows, prev_t = _inserted(conn), time.monotonic()
        while time.monotonic() - start_wall < duration_s:
            time.sleep(every_s)
            rows, now_t = _inserted(conn), time.monotonic()
            sink_lag = conn.execute(
                "SELECT extract(epoch FROM now() - max(ts)) FROM ts_readings WHERE ts > now() - interval '10 minutes'"
            ).fetchone()
            lags = [
                float(r[0])
                for r in conn.execute(
                    "SELECT extract(epoch FROM now() - observed_at) FROM machine_state WHERE observed_at >= %s",
                    (start_ts,),
                )
            ]
            run.samples.append(
                Sample(
                    at=datetime.now(UTC).isoformat(),
                    elapsed_s=round(now_t - start_wall, 1),
                    sink_rows_per_s=round((rows - prev_rows) / (now_t - prev_t)),
                    sink_lag_s=round(float(sink_lag[0]), 2) if sink_lag and sink_lag[0] is not None else None,
                    processor_lag_p50_s=round(percentile(lags, 50), 2) if lags else None,
                    processor_lag_p95_s=round(percentile(lags, 95), 2) if lags else None,
                    machines_reporting=len(lags),
                )
            )
            prev_rows, prev_t = rows, now_t
            s = run.samples[-1]
            print(
                f"{s.elapsed_s:7.1f}s sink {s.sink_rows_per_s:>7} rows/s  sink lag {s.sink_lag_s}s  "
                f"processor lag p50 {s.processor_lag_p50_s}s p95 {s.processor_lag_p95_s}s  "
                f"machines {s.machines_reporting}",
                flush=True,
            )
    return run


def _inserted(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute("SELECT n_tup_ins FROM pg_stat_user_tables WHERE relname = 'ts_readings'").fetchone()
    return int(row[0]) if row else 0


def load_labels(ground_truth_files: list[Path]) -> tuple[list[dict[str, Any]], list[datetime], int]:
    """Labels to score, run starts, and how many labels were not due. A preset schedules faults past a short
    run's end (``duration_s`` in the manifest): those never happened, so they are not scored."""
    labels: list[dict[str, Any]] = []
    starts: list[datetime] = []
    not_due = 0
    for f in ground_truth_files:
        manifest = json.loads(f.read_text())
        start = datetime.fromisoformat(manifest["start"])
        starts.append(start)
        end = start + timedelta(seconds=manifest["duration_s"]) if "duration_s" in manifest else None
        for label in manifest["labels"]:
            if end is not None and datetime.fromisoformat(label["onset"]) >= end:
                not_due += 1
            else:
                labels.append(label)
    return labels, starts, not_due


def detection(dsn: str, ground_truth_files: list[Path]) -> dict[str, Any]:
    """Per injected fault: the first anomaly of an expected type on that machine at or after onset.

    * ``onset_to_detected_s``: fault onset (event time = wall time in a real-time run) to the anomaly row's
      ``detected_at``. Includes the physics: a temperature takes minutes to cross its threshold.
    * ``pipeline_s``: Event Hubs enqueue time of the reading that triggered the anomaly to ``detected_at``: what the
      platform adds (consume, detect, persist).
    """
    labels, starts, not_due = load_labels(ground_truth_files)
    results = []
    with psycopg.connect(dsn) as conn:
        for label in labels:
            onset = datetime.fromisoformat(label["onset"])
            row = conn.execute(
                """SELECT anomaly_type, detected_at, extract(epoch FROM detected_at - %s),
                          extract(epoch FROM detected_at - source_enqueued_at)
                   FROM machine_anomalies
                   WHERE machine_id = %s AND anomaly_type = ANY(%s) AND window_end >= %s
                   ORDER BY detected_at LIMIT 1""",
                (onset, label["machine_id"], label["expected_types"], onset),
            ).fetchone()
            results.append(
                {
                    "kind": label["kind"],
                    "machine_id": label["machine_id"],
                    "onset": label["onset"],
                    "detected": row is not None,
                    "anomaly_type": row[0] if row else None,
                    "onset_to_detected_s": round(float(row[2]), 1) if row else None,
                    "pipeline_s": round(float(row[3]), 3) if row and row[3] is not None else None,
                }
            )
        pipeline = [
            float(r[0])
            for r in conn.execute(
                """SELECT extract(epoch FROM detected_at - source_enqueued_at) FROM machine_anomalies
                   WHERE source_enqueued_at IS NOT NULL AND detected_at >= %s""",
                (min(starts, default=datetime.now(UTC)),),
            )
        ]
    return {
        "faults": results,
        "detected": sum(r["detected"] for r in results),
        "injected": len(results),
        "not_due": not_due,
        "pipeline_all_anomalies": {
            "count": len(pipeline),
            "p50_s": round(percentile(pipeline, 50), 3) if pipeline else None,
            "p95_s": round(percentile(pipeline, 95), 3) if pipeline else None,
            "max_s": round(max(pipeline), 3) if pipeline else None,
        },
    }
