"""Test fixtures.

Database tests run against a dedicated database (``factorypulse_test``) that is dropped, migrated and seeded
(small profile, seed 42) once per session. Requires PostgreSQL from ``docker compose up -d postgres``, or the
CI service container. Without a reachable server, DB tests are skipped locally and fail in CI
(``FP_REQUIRE_DB=1``).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from factorypulse.core.config import Environment, Settings
from factorypulse.seed.generator import PROFILES, SeedResult, seed_database, write_demo_users

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
TEST_DB = "factorypulse_test"
OWNER_URL = os.environ.get(
    "FP_TEST_OWNER_URL", "postgresql+psycopg://fp_owner:fp_owner_dev@localhost:5432/factorypulse"
)
APP_LOGIN = ("fp_app_login", "fp_app_dev")
WORKER_LOGIN = ("fp_worker_login", "fp_worker_dev")


def _url_for(db: str, user: str | None = None, password: str | None = None) -> str:
    url = make_url(OWNER_URL).set(database=db)
    if user:
        url = url.set(username=user, password=password)
    return url.render_as_string(hide_password=False)


def _libpq(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture(scope="session")
def database() -> dict[str, Any]:
    admin = _libpq(OWNER_URL)
    try:
        conn = psycopg.connect(admin, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        if os.environ.get("FP_REQUIRE_DB") == "1":
            raise
        pytest.skip(f"PostgreSQL not reachable ({exc.__class__.__name__}); run `docker compose up -d postgres`")
    with conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
        # Group + login roles are cluster-wide; create them if this server has not been initialised by compose.
        conn.execute("""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fp_app') THEN
                CREATE ROLE fp_app NOLOGIN NOBYPASSRLS; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fp_app_login') THEN
                CREATE ROLE fp_app_login LOGIN PASSWORD 'fp_app_dev' NOBYPASSRLS IN ROLE fp_app; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fp_worker') THEN
                CREATE ROLE fp_worker NOLOGIN NOBYPASSRLS IN ROLE fp_app; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fp_worker_login') THEN
                CREATE ROLE fp_worker_login LOGIN PASSWORD 'fp_worker_dev' NOBYPASSRLS IN ROLE fp_worker; END IF;
            END $$;
        """)
    owner_url = _url_for(TEST_DB)
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.cmd_opts = type("Opts", (), {"x": [f"url={owner_url}"]})()  # type: ignore[assignment]
    command.upgrade(cfg, "head")
    return {
        "owner": owner_url,
        "app": _url_for(TEST_DB, *APP_LOGIN),
        "worker": _url_for(TEST_DB, *WORKER_LOGIN),
        "alembic_cfg": cfg,
    }


@pytest.fixture(scope="session")
def seeded(database: dict[str, str], tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    engine = create_engine(database["owner"])
    with engine.begin() as conn:
        result = seed_database(conn, PROFILES["small"], seed=42)
    engine.dispose()
    state_dir = tmp_path_factory.mktemp("devstate")
    write_demo_users(result, state_dir)
    return {"result": result, "state_dir": state_dir}


@pytest.fixture(scope="session")
def settings(database: dict[str, str], seeded: dict[str, Any]) -> Settings:
    return Settings(
        environment=Environment.TEST,
        database_url=database["app"],
        database_owner_url=database["owner"],
        worker_database_url=database["worker"],
        dev_auth_enabled=True,
        dev_state_dir=seeded["state_dir"],
        log_level="WARNING",
        rate_limit_enabled=False,  # suites send bursts on purpose; tests/integration/test_hardening.py enables it
    )


@pytest.fixture(scope="session")
def client(settings: Settings) -> Iterator[Any]:
    from fastapi.testclient import TestClient

    from factorypulse.api.app import create_app

    app = create_app(settings)
    with TestClient(app) as c:
        c.app_state = app.state  # type: ignore[attr-defined]
        yield c


@pytest.fixture(scope="session")
def demo_users(seeded: dict[str, Any]) -> list[dict[str, Any]]:
    result: SeedResult = seeded["result"]
    return result.demo_users


@pytest.fixture(scope="session")
def user_of(demo_users: list[dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    def find(role: str, org: str = "acme-precision", nth: int = 0) -> dict[str, Any]:
        matches = [u for u in demo_users if u["role"] == role and u["org"] == org]
        return matches[nth]

    return find


@pytest.fixture(scope="session")
def auth(client: Any, user_of: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, str]]:
    """``auth("plant_manager", org="borealis-components")`` -> Authorization header for that demo user."""
    cache: dict[tuple[str, str, int], dict[str, str]] = {}

    def headers(role: str, org: str = "acme-precision", nth: int = 0) -> dict[str, str]:
        key = (role, org, nth)
        if key not in cache:
            u = user_of(role, org, nth)
            token = client.app_state.dev_issuer.issue(oid=u["oid"], email=u["email"])
            cache[key] = {"Authorization": f"Bearer {token}"}
        return cache[key]

    return headers


@pytest.fixture
def app_conn(database: dict[str, str]) -> Iterator[psycopg.Connection[Any]]:
    """A raw connection as the runtime role (RLS applies). Rolled back after each test."""
    with psycopg.connect(_libpq(database["app"])) as conn:
        yield conn
        conn.rollback()


@pytest.fixture
def owner_conn(database: dict[str, str]) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(_libpq(database["owner"])) as conn:
        yield conn
        conn.rollback()


def set_ctx(conn: psycopg.Connection[Any], org_id: str | None) -> None:
    conn.execute("SELECT set_config('app.org_id', %s, true)", (org_id or "",))


def first_id(client: Any, headers: dict[str, str], path: str, **params: Any) -> str:
    r = client.get(f"/api/v1/{path}", headers=headers, params={"limit": 1, **params})
    assert r.status_code == 200, r.text
    return str(r.json()["items"][0]["id"])
