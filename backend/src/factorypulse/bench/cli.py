"""``fp-bench``: local performance benchmarks (M10). Results go to ``bench/results/`` as JSON; docs/benchmarks.md
explains the method and records the numbers.

Examples (against the benchmark database, see ``make bench-db``):
    fp-bench queries --iterations 200                           # time-series queries on the backfilled store
    fp-bench watch --duration 900 --out ingest.json             # sample the pipeline while fp-sim drives it
    fp-bench detection --ground-truth gt-*.json                 # detection latency against ground truth
    fp-bench agents --since 2026-12-14T20:00:00Z                # agent latency for the runs of a load run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import subprocess
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factorypulse.core.config import get_settings

RESULTS = Path(__file__).resolve().parents[4] / "bench" / "results"


def environment() -> dict[str, Any]:
    """The hardware and software the numbers were measured on."""
    env: dict[str, Any] = {"python": platform.python_version(), "machine": platform.machine()}
    for key, cmd in {
        "cpu": ["sysctl", "-n", "machdep.cpu.brand_string"],
        "cores": ["sysctl", "-n", "hw.ncpu"],
        "memory_bytes": ["sysctl", "-n", "hw.memsize"],
        "docker": ["docker", "info", "--format", "{{.NCPU}} CPUs, {{.MemTotal}} bytes, {{.ServerVersion}}"],
    }.items():
        try:
            env[key] = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=True).stdout.strip()  # noqa: S603
        except (OSError, subprocess.SubprocessError):
            env[key] = None
    return env


def _write(name: str, payload: dict[str, Any], out: Path | None) -> Path:
    path = out or RESULTS / f"{datetime.now(UTC):%Y-%m-%d}-{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"measured_at": datetime.now(UTC).isoformat(), "environment": environment(), **payload},
            indent=2,
            default=str,
        )
    )
    return path


def _libpq(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fp-bench", description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    q = sub.add_parser("queries", help="time-series query latency")
    q.add_argument("--iterations", type=int, default=200)
    q.add_argument("--end", help="end of every query window (ISO 8601, default: the newest reading)")
    w = sub.add_parser("watch", help="sample ingestion rate and lag")
    w.add_argument("--duration", type=float, default=600)
    w.add_argument("--every", type=float, default=5)
    d = sub.add_parser("detection", help="detection latency against ground-truth manifests")
    d.add_argument("--ground-truth", type=Path, nargs="+", required=True)
    c = sub.add_parser("consumers", help="stream-processor / ts-sink capacity without the Event Hubs emulator")
    c.add_argument(
        "--roles", nargs="+", default=["stream-processor", "ts-sink"], choices=["stream-processor", "ts-sink"]
    )
    c.add_argument("--replicas", type=int, default=1)
    c.add_argument("--ticks", type=int, default=120, help="seconds of fleet telemetry (5,000 msg per second)")
    c.add_argument("--start", required=True, help="event time of the first tick (ISO 8601); use a fresh window")
    c.add_argument("--per-event", type=int, default=10)
    a = sub.add_parser("agents", help="agent run latency")
    a.add_argument("--since", required=True, help="count runs queued at or after this time (ISO 8601)")
    a.add_argument("--until", help="ignore runs queued at or after this time (ISO 8601), e.g. the run's end")
    for p in (q, w, d, c, a):
        p.add_argument("--out", type=Path, help="result file (default: bench/results/<date>-<command>.json)")
    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command == "queries":
        from factorypulse.bench import queries

        payload = asyncio.run(
            queries.run(
                settings.database_url,
                settings.database_owner_url,
                args.iterations,
                end_at=datetime.fromisoformat(args.end) if args.end else None,
            )
        )
        for c in payload["cases"]:
            print(
                f"{c['name']:<24} p50 {c['p50_ms']:>8} ms  p95 {c['p95_ms']:>8} ms  p99 {c['p99_ms']:>8} ms  "
                f"rows {c['mean_rows']}"
            )
    elif args.command == "watch":
        from factorypulse.bench import ingest

        run = ingest.watch(_libpq(settings.database_owner_url), args.duration, args.every)
        payload = asdict(run)
    elif args.command == "detection":
        from factorypulse.bench import ingest

        payload = ingest.detection(_libpq(settings.database_owner_url), args.ground_truth)
        for f in payload["faults"]:
            print(
                f"{f['kind']:<22} detected={f['detected']!s:<5} onset→detected {f['onset_to_detected_s']} s  "
                f"pipeline {f['pipeline_s']} s"
            )
        print(json.dumps(payload["pipeline_all_anomalies"]))
    elif args.command == "consumers":
        from factorypulse.bench import consumers

        start = datetime.fromisoformat(args.start.replace("Z", "+00:00"))
        payload = consumers.run(args.roles, args.replicas, args.ticks, start, args.per_event)
        print(json.dumps(payload["summary"], indent=2))
    else:
        from factorypulse.bench import agents

        until = datetime.fromisoformat(args.until.replace("Z", "+00:00")) if args.until else None
        payload = asyncio.run(agents.run(settings, datetime.fromisoformat(args.since.replace("Z", "+00:00")), until))
        print(json.dumps(payload["summary"], indent=2))
    print(f"wrote {_write(args.command, payload, args.out)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
