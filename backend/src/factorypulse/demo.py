"""``fp-demo``: local demo helpers (refused outside local/test environments).

    fp-demo incident [--kind overheating] [--org acme-precision] [--machine TAG]

Creates a fresh incident on the demo maintenance technician's line by running 13 minutes of simulated telemetry
(ending now; the fault starts at minute 7.5 and runs long enough to cross the critical threshold) through the real
stream processor and correlator. The running agent worker then investigates it. Earlier demo state on that line
(open incidents, pending approvals, open work orders) is closed first, with audit events, so the demo starts from a
clean slate. Prints the incident as JSON.

Only the target machine is simulated. Telemetry is idempotent by sequence number (replays must not duplicate it), so
the back-dated window needs a machine that has reported nothing since the window starts. Without ``--machine`` the
demo picks the first such machine on the line; it fails loudly rather than report an earlier incident.

The Event Hubs path for the same scenario is ``make sim SCENARIO=overheating`` with the streaming workers up.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, text

from factorypulse.core.config import Environment, get_settings
from factorypulse.core.db import make_sync_engine
from factorypulse.core.telemetry import configure_from_settings, shutdown, trace_id_of
from factorypulse.simulator.fleet import load_fleet
from factorypulse.simulator.inprocess import simulate
from factorypulse.simulator.scenarios import Injection, Kind
from factorypulse.stream.runner import worker_sessionmaker

ONSET_S = 450
DURATION_S = 780
RESET_NOTE = "Closed by fp-demo before a new demo run"


def _audit(conn: Connection, org: Any, action: str, rtype: str, rid: Any) -> None:
    conn.execute(
        text("""INSERT INTO audit_events (organization_id, actor_type, action, resource_type, resource_id, outcome,
                    details) VALUES (:o, 'SYSTEM', :a, :t, :r, 'SUCCESS', CAST(:d AS jsonb))"""),
        {"o": org, "a": action, "t": rtype, "r": rid, "d": json.dumps({"reason": RESET_NOTE})},
    )


def _reset_line(conn: Connection, org: Any, line_id: Any) -> dict[str, int]:
    conn.execute(text("SELECT set_config('app.org_id', :o, true)"), {"o": str(org)})
    counts = {"incidents": 0, "approvals": 0, "work_orders": 0}
    for (rid,) in conn.execute(
        text("""UPDATE approval_requests a SET status = 'CANCELLED', version = a.version + 1, updated_at = now()
                FROM machines m WHERE m.id = a.machine_id AND m.line_id = :l AND a.status = 'PENDING'
                RETURNING a.id"""),
        {"l": line_id},
    ):
        _audit(conn, org, "approval.cancel", "approval_request", rid)
        counts["approvals"] += 1
    for (rid,) in conn.execute(
        text("""UPDATE maintenance_work_orders w SET status = 'CANCELLED', version = w.version + 1, updated_at = now(),
                    resolution_notes = :n
                FROM machines m WHERE m.id = w.machine_id AND m.line_id = :l
                  AND w.status IN ('REQUESTED','APPROVED','SCHEDULED','IN_PROGRESS') RETURNING w.id"""),
        {"l": line_id, "n": RESET_NOTE},
    ):
        _audit(conn, org, "work_order.transition", "maintenance_work_order", rid)
        counts["work_orders"] += 1
    for (rid,) in conn.execute(
        text("""UPDATE incidents SET status = 'RESOLVED', resolved_at = now(), resolution_note = :n,
                    version = version + 1, updated_at = now()
                WHERE line_id = :l AND status <> 'RESOLVED' RETURNING id"""),
        {"l": line_id, "n": RESET_NOTE},
    ):
        _audit(conn, org, "incident.update", "incident", rid)
        counts["incidents"] += 1
    return counts


def incident(kind: Kind, org_slug: str, machine_tag: str | None) -> dict[str, Any]:
    settings = get_settings()
    if settings.environment not in (Environment.LOCAL, Environment.TEST):
        raise SystemExit("fp-demo only runs in local or test environments")
    engine = make_sync_engine(settings.database_owner_url, settings)
    with engine.begin() as conn:
        row = conn.execute(
            text("""SELECT o.id AS org, ra.scope_id AS line FROM role_assignments ra
                    JOIN users u ON u.id = ra.user_id JOIN organizations o ON o.id = u.organization_id
                    WHERE o.slug = :s AND ra.role_key = 'maintenance_technician' AND ra.scope_type = 'LINE'
                    ORDER BY u.email LIMIT 1"""),
            {"s": org_slug},
        ).first()
        if row is None:
            raise SystemExit(f"no demo technician line in {org_slug}: run `make seed` first")
        fleet = [m for m in load_fleet(conn, org_slug=org_slug) if m.info.line_id == row.line]
        if machine_tag and not any(m.asset_tag == machine_tag for m in fleet):
            raise SystemExit(f"machine {machine_tag} is not on the demo line")
        reset = _reset_line(conn, row.org, row.line)
        started = datetime.now(UTC).replace(microsecond=0)
        start = started - timedelta(seconds=DURATION_S)
        # The stream processor drops readings at or below a machine's last processed sequence (duplicates), so a
        # back-dated window only works on a machine that has reported nothing since the window starts.
        last_seen: dict[Any, datetime] = {
            r[0]: r[1]
            for r in conn.execute(
                text("SELECT machine_id, observed_at FROM machine_state WHERE machine_id = ANY(:ids)"),
                {"ids": [m.info.machine_id for m in fleet]},
            )
        }
        candidates = [m for m in fleet if not machine_tag or m.asset_tag == machine_tag]
        target = next((m for m in candidates if last_seen.get(m.info.machine_id, start) <= start), None)
        if target is None:
            wait = min(last_seen[m.info.machine_id] for m in candidates) + timedelta(seconds=DURATION_S) - started
            which = machine_tag or "every machine on the demo line"
            raise SystemExit(
                f"{which} reported telemetry in the last {DURATION_S // 60} minutes (an earlier demo run, or a live "
                f"simulator), so a back-dated scenario would be discarded as duplicates; retry in "
                f"{int(wait.total_seconds()) + 1} s, or stop the live simulator"
            )
    engine.dispose()

    async def run() -> None:
        sm = worker_sessionmaker(settings)
        try:
            injections = [Injection(kind, ONSET_S, DURATION_S, [target.info.machine_id])]
            await simulate(
                sm,
                [target],
                injections,
                DURATION_S,
                start=start,
                store_all=True,
                correlate=True,
                seed=int(start.timestamp()),
            )
        finally:
            await sm.kw["bind"].dispose()

    asyncio.run(run())
    engine = make_sync_engine(settings.database_owner_url, settings)
    with engine.connect() as conn:
        inc = conn.execute(
            text("""SELECT id, title, severity, status, last_agent_task_at IS NOT NULL AS agent_requested
                    FROM incidents WHERE :m = ANY(machine_ids) AND created_at >= :t
                    ORDER BY created_at DESC LIMIT 1"""),
            {"m": target.info.machine_id, "t": started},
        ).first()
        # The trace that continues through the agent, the approval and the execution (open it in the dashboard).
        trace_id = None
        if inc is not None:
            tp = conn.execute(
                text("""SELECT envelope->>'traceparent' FROM bus_messages
                        WHERE queue = 'agent-tasks' AND envelope->'data'->>'incident_id' = :i
                        ORDER BY seq DESC LIMIT 1"""),
                {"i": str(inc.id)},
            ).scalar()
            trace_id = trace_id_of(tp)
    engine.dispose()
    if inc is None:
        raise SystemExit("the scenario raised no new incident; check the stream processor thresholds")
    return {
        "incident_id": str(inc.id),
        "title": inc.title,
        "severity": inc.severity,
        "status": inc.status,
        "agent_requested": inc.agent_requested,
        "trace_id": trace_id,
        "machine_id": str(target.info.machine_id),
        "asset_tag": target.asset_tag,
        "reset": reset,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fp-demo", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    inc = sub.add_parser("incident", help="raise a fresh incident on the demo line")
    inc.add_argument("--kind", choices=[k.value for k in Kind if k is not Kind.FACTORY_DOWNTIME], default="overheating")
    inc.add_argument("--org", default="acme-precision")
    inc.add_argument("--machine", help="asset tag on the demo line (default: the first one free to run a scenario)")
    args = parser.parse_args(argv)
    configure_from_settings(get_settings(), "factorypulse-demo")
    try:
        result = incident(Kind(args.kind), args.org, args.machine)
    finally:
        shutdown()
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
