"""Database engine and tenant-scoped transactions.

Every unit of work runs in a transaction that first sets transaction-local tenant context
(``set_config(..., true)``), which is what the RLS policies read. Transaction-local settings are safe with
PgBouncer transaction pooling; session-level ``SET`` would leak context between requests.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import Engine, create_engine, event, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from factorypulse.core.config import Settings

_pg_token: Any = None


def _use_entra_token(engine: Engine) -> None:
    """Azure Database for PostgreSQL with Entra auth: the URL carries the identity name as user and no password;
    each new connection gets a current access token as its password (tokens last about an hour; pooled
    connections stay valid after their token expires)."""
    global _pg_token
    if _pg_token is None:
        from factorypulse.core.azure import POSTGRES_SCOPE, TokenCache

        _pg_token = TokenCache(POSTGRES_SCOPE)

    @event.listens_for(engine, "do_connect")
    def _provide_token(dialect: Any, conn_rec: Any, cargs: Any, cparams: dict[str, Any]) -> None:
        cparams["password"] = _pg_token.get()


def make_async_engine(url: str, settings: Settings, **kwargs: Any) -> AsyncEngine:
    engine = create_async_engine(url, pool_pre_ping=True, **kwargs)
    if settings.database_auth == "entra":
        _use_entra_token(engine.sync_engine)
    return engine


def make_sync_engine(url: str, settings: Settings, **kwargs: Any) -> Engine:
    engine = create_engine(url, **kwargs)
    if settings.database_auth == "entra":
        _use_entra_token(engine)
    return engine


class Database:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine: AsyncEngine = make_async_engine(settings.database_url, settings, pool_size=settings.db_pool_size)
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False)

    async def dispose(self) -> None:
        await self.engine.dispose()

    @asynccontextmanager
    async def transaction(
        self,
        *,
        org_id: uuid.UUID | None,
        user_id: uuid.UUID | None = None,
        actor_type: str = "USER",
        is_platform_admin: bool = False,
    ) -> AsyncIterator[AsyncSession]:
        """Open a transaction with tenant context applied. ``org_id=None`` sees no tenant rows (fail closed)."""
        async with self.sessionmaker() as session, session.begin():
            await set_tenant_context(
                session,
                org_id=org_id,
                user_id=user_id,
                actor_type=actor_type,
                is_platform_admin=is_platform_admin,
            )
            yield session


async def set_tenant_context(
    session: AsyncSession,
    *,
    org_id: uuid.UUID | None,
    user_id: uuid.UUID | None = None,
    actor_type: str = "USER",
    is_platform_admin: bool = False,
) -> None:
    await session.execute(
        select(
            func.set_config("app.org_id", str(org_id) if org_id else "", True),
            func.set_config("app.user_id", str(user_id) if user_id else "", True),
            func.set_config("app.actor_type", actor_type, True),
            func.set_config("app.is_platform_admin", "true" if is_platform_admin else "false", True),
        )
    )
