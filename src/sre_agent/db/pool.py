"""AsyncConnectionPool lifecycle management for agent-db (PostgreSQL 16)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg_pool import AsyncConnectionPool

DEFAULT_AGENT_DB_DSN = "postgresql://faultward:faultward@localhost:5433/agent_db"


def resolve_agent_db_dsn(dsn: str | None = None) -> str:
    """Resolve agent-db DSN from explicit argument, environment, or local default."""
    if dsn:
        return dsn
    return os.getenv("AGENT_DB_DSN", DEFAULT_AGENT_DB_DSN)


def create_async_pool(
    dsn: str | None = None,
    *,
    min_size: int = 1,
    max_size: int = 10,
) -> AsyncConnectionPool:
    """Create an unopened psycopg AsyncConnectionPool configured for agent-db."""
    return AsyncConnectionPool(
        conninfo=resolve_agent_db_dsn(dsn),
        min_size=min_size,
        max_size=max_size,
        open=False,
        kwargs={"autocommit": False},
    )


@asynccontextmanager
async def open_async_pool(
    dsn: str | None = None,
    *,
    min_size: int = 1,
    max_size: int = 10,
) -> AsyncIterator[AsyncConnectionPool]:
    """Context manager that opens and cleanly closes an AsyncConnectionPool."""
    pool = create_async_pool(dsn, min_size=min_size, max_size=max_size)
    await pool.open(wait=True)
    try:
        yield pool
    finally:
        await pool.close()


async def check_db_health(pool: AsyncConnectionPool) -> bool:
    """Return True if agent-db responds to a simple SELECT 1 probe."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT 1")
        row = await cur.fetchone()
        return row is not None and row[0] == 1
