"""Database engine and tenant-scoped transactions.

Every unit of work runs in a transaction that first sets transaction-local tenant context
(``set_config(..., true)``), which is what the RLS policies read. Transaction-local settings are safe with
PgBouncer transaction pooling; session-level ``SET`` would leak context between requests.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from factorypulse.core.config import Settings


class Database:
    def __init__(self, settings: Settings) -> None:
        self.engine: AsyncEngine = create_async_engine(
            settings.database_url, pool_size=settings.db_pool_size, pool_pre_ping=True
        )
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
