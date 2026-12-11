"""``fp-seed``: seed synthetic tenants and sync the RBAC catalog.

fp-seed seed --profile small [--seed 42] [--reset]
fp-seed sync-catalog
"""

from __future__ import annotations

import argparse
import sys
import time

from sqlalchemy import text

from factorypulse.authz.sync import sync_catalog
from factorypulse.core.config import Environment, get_settings
from factorypulse.core.db import make_sync_engine
from factorypulse.seed.generator import PROFILES, reset_database, seed_database, write_demo_users
from factorypulse.seed.history import seed_history


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fp-seed", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p_seed = sub.add_parser("seed", help="insert a deterministic synthetic dataset")
    p_seed.add_argument("--profile", choices=sorted(PROFILES), default="small")
    p_seed.add_argument("--seed", type=int, default=42)
    p_seed.add_argument("--reset", action="store_true", help="delete all tenant data first (local/test only)")
    p_seed.add_argument(
        "--history-days", type=int, default=14, help="days of synthetic hourly production history (0: none)"
    )
    sub.add_parser("sync-catalog", help="sync roles/permissions tables with permissions.yaml")
    args = parser.parse_args(argv)

    settings = get_settings()
    engine = make_sync_engine(settings.database_owner_url, settings)
    with engine.begin() as conn:
        if args.command == "sync-catalog":
            sync_catalog(conn)
            print("catalog synced")
            return 0

        if args.reset:
            if settings.environment not in (Environment.LOCAL, Environment.TEST, Environment.DEV):
                print("refusing to reset outside local/test/dev", file=sys.stderr)
                return 2
            reset_database(conn)
        elif conn.scalar(text("SELECT count(*) FROM organizations")):
            print("database already contains organizations; use --reset to replace them", file=sys.stderr)
            return 1
        started = time.perf_counter()
        result = seed_database(conn, PROFILES[args.profile], args.seed)
        if args.history_days > 0:
            result.counts.update(seed_history(conn, days=args.history_days, seed=args.seed))
    path = write_demo_users(result, settings.dev_state_dir)
    print(f"seeded profile={result.profile} seed={result.seed} in {time.perf_counter() - started:.1f}s")
    for key, value in result.counts.items():
        print(f"  {key:<18}{value:>8}")
    print(f"demo users written to {path} ({len(result.demo_users)} identities)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
