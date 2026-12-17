"""``fp-sim``: deterministic industrial telemetry simulator.

Examples:
    fp-sim scenarios
    fp-sim run --scenario overheating --duration 1800                       # real time, to Event Hubs
    fp-sim run --scenario mixed --duration 7200 --speed 0 \\
        --start 2026-12-01T06:00:00Z --ground-truth gt.json                 # as fast as possible (replay)
    fp-sim run --scenario-file my-scenario.yaml --transport jsonl --out telemetry.jsonl
    fp-sim evaluate --scenario mixed --duration 6600 --seeds 3 5 8          # detector precision / recall
    fp-sim business --scenario business_mixed --hours 6 --seed 7           # business rules (writes to the DB)
    fp-sim business --scenario supplier_disruption --transport http         # through the API's ERP/MES feed
    fp-sim backfill --hours 17 --interval 30                               # history straight into the store (M10)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml

from factorypulse.core.config import get_settings
from factorypulse.core.db import make_sync_engine
from factorypulse.core.telemetry import configure_from_settings, shutdown
from factorypulse.events.models import MachineTelemetry
from factorypulse.simulator import backfill, business
from factorypulse.simulator.engine import Simulator
from factorypulse.simulator.evaluate import run_evaluation
from factorypulse.simulator.fleet import MachineSpec, load_fleet, synthetic_fleet
from factorypulse.simulator.scenarios import from_spec, ground_truth, preset
from factorypulse.simulator.transports import EventHubTransport, IoTHubTransport, JsonLinesTransport, Transport

PRESETS = [
    "healthy",
    "overheating",
    "gradual_degradation",
    "abnormal_vibration",
    "sudden_failure",
    "factory_downtime",
    "mixed",
]


def _fleet(args: argparse.Namespace) -> list[MachineSpec]:
    if args.synthetic:
        return synthetic_fleet()
    engine = make_sync_engine(get_settings().database_owner_url, get_settings())
    with engine.connect() as conn:
        fleet = load_fleet(conn, org_slug=args.org, factory_code=args.factory, line_limit=args.lines)
    if not fleet:
        sys.exit("no machines found: seed the database first (make seed) or use --synthetic")
    shard = getattr(args, "shard", None)
    if shard:  # i/n: every n-th machine from i, so n processes together drive the whole fleet (M10 load tests)
        i, n = (int(x) for x in shard.split("/"))
        if not 0 <= i < n:
            sys.exit("--shard must be i/n with 0 <= i < n")
        fleet = fleet[i::n]
    return fleet


def _start(value: str | None) -> datetime:
    if value is None:
        return datetime.now(UTC).replace(microsecond=0)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def _run(args: argparse.Namespace) -> None:
    fleet = _fleet(args)
    start = _start(args.start)
    if args.scenario_file:
        spec = yaml.safe_load(Path(args.scenario_file).read_text())  # noqa: ASYNC240
        injections = from_spec(spec.get("injections", []), fleet)
        args.seed = spec.get("seed", args.seed)
    else:
        injections = preset(args.scenario, fleet, args.seed)
    if args.ground_truth:
        labels = [g.as_dict() for g in ground_truth(injections, start)]
        Path(args.ground_truth).write_text(  # noqa: ASYNC240
            json.dumps(
                {"seed": args.seed, "start": start.isoformat(), "duration_s": args.duration, "labels": labels},
                indent=2,
            )
        )
    settings = get_settings()
    transport: Transport
    if args.transport == "eventhubs":
        transport = EventHubTransport(settings, max_events_per_s=args.max_rate, per_event=args.per_event)
    elif args.transport == "iothub":
        if not settings.iothub_hostname:
            raise SystemExit("--transport iothub needs FP_IOTHUB_HOSTNAME")
        transport = IoTHubTransport(settings.iothub_hostname)
    else:
        transport = JsonLinesTransport(args.out)
    sim = Simulator(fleet, seed=args.seed, start=start, interval_s=args.interval, injections=injections)
    print(
        f"simulating {len(fleet)} machines from {start.isoformat()} for {args.duration}s "
        f"(scenario={args.scenario_file or args.scenario}, seed={args.seed}, speed={args.speed or 'max'})",
        file=sys.stderr,
    )
    wall_start = time.monotonic()
    sent = 0
    # Messages are buffered and flushed at most every --linger seconds of wall time, the way a gateway batches: one
    # send per partition per flush instead of per tick keeps request rates sane.
    buffer: list[MachineTelemetry] = []
    # Keep a flush to about one linger period of the rate limit, so partitions stay interleaved in event time.
    flush_at = (
        max(len(fleet), int(args.max_rate * args.linger)) if args.transport == "eventhubs" and args.max_rate else 20_000
    )
    last_flush = time.monotonic()
    try:
        for tick in sim.ticks(args.duration):
            if args.speed:
                due = (tick.ts - start).total_seconds() / args.speed
                delay = due - (time.monotonic() - wall_start)
                if delay > 0:
                    if buffer:
                        await transport.send(buffer)
                        sent, buffer, last_flush = sent + len(buffer), [], time.monotonic()
                    await asyncio.sleep(delay)
            buffer.extend(tick.messages)
            if len(buffer) >= flush_at or time.monotonic() - last_flush >= args.linger:
                await transport.send(buffer)
                sent, buffer, last_flush = sent + len(buffer), [], time.monotonic()
        if buffer:
            await transport.send(buffer)
            sent += len(buffer)
    finally:
        await transport.close()
    elapsed = time.monotonic() - wall_start
    if isinstance(transport, EventHubTransport) and transport.throttled:
        print(f"warning: throttled {transport.throttled} times by Event Hubs; lower --max-rate", file=sys.stderr)
    print(f"sent {sent} messages in {elapsed:.1f}s ({sent / max(elapsed, 1e-9):.0f} msg/s)", file=sys.stderr)


def _evaluate(args: argparse.Namespace) -> None:
    fleet = synthetic_fleet() if args.synthetic else _fleet(args)
    start = _start(args.start or "2026-12-01T06:00:00Z")
    for seed in args.seeds:
        result = run_evaluation(
            fleet, preset(args.scenario, fleet, seed), seed=seed, start=start, duration_s=args.duration
        )
        print(json.dumps({"scenario": args.scenario, "seed": seed, **result.summary()}))


def _business(args: argparse.Namespace) -> None:
    settings = get_settings()
    engine = make_sync_engine(settings.database_owner_url, settings)
    kinds = business.BUSINESS_PRESETS[args.scenario]
    with engine.connect() as conn:
        world = business.load_world(conn, args.org)
    engine.dispose()
    start = _start(args.start) if args.start else business.default_start(args.hours)
    events, labels = business.generate(world, kinds, seed=args.seed, start=start, hours=args.hours)
    if args.ground_truth:
        Path(args.ground_truth).write_text(json.dumps([lb.as_dict() for lb in labels], indent=2))
    if args.transport == "jsonl":
        out = args.out.open("w") if args.out else sys.stdout
        for e in events:
            out.write(json.dumps(e.body()) + "\n")
    elif args.transport == "http":
        _post_events(args.api_url, world, events)
    else:
        result = asyncio.run(business.evaluate(settings, world, events, labels))
        print(json.dumps({"scenario": args.scenario, "seed": args.seed, **result.summary()}))
        for line in result.rejected[:10]:
            print(f"rejected: {line}", file=sys.stderr)


def _post_events(api_url: str, world: business.World, events: list[business.FeedEvent]) -> None:
    """Send through the API as the tenant's integration identity (dev token issuer: local only)."""
    import httpx

    with httpx.Client(base_url=api_url, timeout=30) as http:
        token = http.post(
            "/api/v1/dev-auth/token", json={"oid": str(world.integration_oid), "email": world.integration_email}
        )
        token.raise_for_status()
        headers = {"Authorization": f"Bearer {token.json()['access_token']}"}
        codes: dict[int, int] = {}
        for e in events:
            r = http.post("/api/v1/integrations/erp/events", headers=headers, json=e.body())
            codes[r.status_code] = codes.get(r.status_code, 0) + 1
    print(json.dumps({"events": len(events), "status_codes": codes}))


def _backfill(args: argparse.Namespace) -> None:
    settings = get_settings()
    args.synthetic = False
    fleet = _fleet(args)
    p = backfill.plan(args.hours, args.interval, args.seed, _start(args.end) if args.end else None)
    print(json.dumps(backfill.describe(p, fleet)))
    if args.dry_run:
        return
    dsn = backfill.libpq_dsn(settings.database_owner_url)
    if backfill.window_has_data(dsn, fleet, p):
        sys.exit("the window already holds readings for these machines: delete them or choose another --end")
    r = backfill.run_backfill(dsn, fleet, p, args.workers)
    print(
        json.dumps(
            {
                "machines": r.machines,
                "workers": r.workers,
                "readings": r.readings,
                "minute_rows": r.minute_rows,
                "seconds": round(r.seconds, 1),
                "readings_per_second": round(r.readings_per_second),
            }
        )
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fp-sim", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("scenarios", help="list built-in scenario presets")

    def fleet_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--org", help="organization slug (default: all)")
        p.add_argument("--factory", help="factory code (default: all)")
        p.add_argument("--lines", type=int, help="limit to the first N lines")
        p.add_argument("--synthetic", action="store_true", help="use a DB-free synthetic fleet")
        p.add_argument("--seed", type=int, default=42)
        p.add_argument("--start", help="simulation start (ISO 8601, default: now)")
        p.add_argument("--duration", type=float, default=600, help="simulated seconds")

    run = sub.add_parser("run", help="generate telemetry")
    fleet_args(run)
    group = run.add_mutually_exclusive_group()
    group.add_argument("--scenario", choices=PRESETS, default="healthy")
    group.add_argument("--scenario-file", help="YAML scenario file")
    run.add_argument("--interval", type=float, default=1.0, help="seconds between readings per machine")
    run.add_argument("--speed", type=float, default=1.0, help="time multiplier; 0 = as fast as possible")
    run.add_argument("--linger", type=float, default=1.0, help="max seconds to buffer before sending")
    run.add_argument("--max-rate", type=float, default=800, help="Event Hubs events/s cap (0 = none)")
    run.add_argument("--transport", choices=["eventhubs", "iothub", "jsonl"], default="eventhubs")
    run.add_argument("--out", type=Path, help="JSON Lines output file (default stdout)")
    run.add_argument("--ground-truth", help="write ground-truth labels to this JSON file")
    run.add_argument(
        "--per-event", type=int, default=1, help="machine messages per Event Hubs event (gateway batching)"
    )
    run.add_argument("--shard", help="i/n: drive every n-th machine starting at i (parallel load generators)")

    ev = sub.add_parser("evaluate", help="score detectors against ground truth (no I/O)")
    fleet_args(ev)
    ev.add_argument("--scenario", choices=PRESETS, default="mixed")
    ev.add_argument("--seeds", type=int, nargs="+", default=[3, 5, 8])

    biz = sub.add_parser("business", help="ERP/MES business scenarios (M5); evaluates the business rules")
    biz.add_argument("--scenario", choices=list(business.BUSINESS_PRESETS), default="business_mixed")
    biz.add_argument("--org", default="acme-precision")
    biz.add_argument("--hours", type=int, default=6, help="simulated hours (ending about now)")
    biz.add_argument("--start", help="first event time (ISO 8601, default: now - hours)")
    biz.add_argument("--seed", type=int, default=7, help="one run per seed: reseed the database between runs")
    biz.add_argument("--transport", choices=["inprocess", "http", "jsonl"], default="inprocess")
    biz.add_argument("--api-url", default="http://localhost:8000")
    biz.add_argument("--out", type=Path, help="JSON Lines output file (jsonl transport)")
    biz.add_argument("--ground-truth", help="write ground-truth labels to this JSON file")

    bf = sub.add_parser("backfill", help="bulk-load healthy history into the local time-series store (M10)")
    bf.add_argument("--org", help="organization slug (default: all)")
    bf.add_argument("--factory", help="factory code (default: all)")
    bf.add_argument("--lines", type=int, help="limit to the first N lines")
    bf.add_argument("--seed", type=int, default=42)
    bf.add_argument("--hours", type=float, default=24, help="history length, ending at --end")
    bf.add_argument("--end", help="end of the window (ISO 8601, default: now)")
    bf.add_argument("--interval", type=int, default=60, help="seconds between readings per machine")
    bf.add_argument("--workers", type=int, help="worker processes (default: CPUs - 2)")
    bf.add_argument("--dry-run", action="store_true", help="print the plan and exit")

    args = parser.parse_args(argv)
    if args.command == "scenarios":
        print("\n".join(PRESETS + list(business.BUSINESS_PRESETS)))
    elif args.command == "business":
        _business(args)
    elif args.command == "backfill":
        _backfill(args)
    elif args.command == "run":
        configure_from_settings(get_settings(), "factorypulse-simulator")
        try:
            asyncio.run(_run(args))
        finally:
            shutdown()
    else:
        _evaluate(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
