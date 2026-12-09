"""Migrations must apply, fully reverse and re-apply on an empty database."""

import os
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from tests.conftest import OWNER_URL, _libpq, _url_for

pytestmark = pytest.mark.db
BACKEND = Path(__file__).resolve().parents[2]
DB = "factorypulse_migrations_test"


def test_upgrade_downgrade_upgrade(database: Any) -> None:  # depends on `database` for role setup
    with psycopg.connect(_libpq(OWNER_URL), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DB}")
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    cfg.cmd_opts = type("Opts", (), {"x": [f"url={_url_for(DB)}"]})()  # type: ignore[assignment]
    try:
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        with psycopg.connect(_libpq(_url_for(DB))) as conn:
            leftover = conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            ).fetchone()
            assert leftover == (0,)
        command.upgrade(cfg, "head")
    finally:
        if not os.environ.get("FP_KEEP_TEST_DB"):
            with psycopg.connect(_libpq(OWNER_URL), autocommit=True) as conn:
                conn.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)")
