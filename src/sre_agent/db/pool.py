"""agent-db（PostgreSQL 16）异步连接池生命周期管理。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg_pool import AsyncConnectionPool

DEFAULT_AGENT_DB_DSN = "postgresql://faultward:faultward@localhost:5433/agent_db"


def resolve_agent_db_dsn(dsn: str | None = None) -> str:
    """按优先级解析 agent-db 连接串：显式入参 > 环境变量 > 本地默认值。"""
    if dsn:
        return dsn
    return os.getenv("AGENT_DB_DSN", DEFAULT_AGENT_DB_DSN)


def create_async_pool(
    dsn: str | None = None,
    *,
    min_size: int = 1,
    max_size: int = 10,
) -> AsyncConnectionPool:
    """创建尚未打开的 psycopg 异步连接池实例（关闭 autocommit 以显式控制事务）。"""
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
    """异步上下文管理器：自动打开并在退出时优雅关闭连接池。"""
    pool = create_async_pool(dsn, min_size=min_size, max_size=max_size)
    await pool.open(wait=True)
    try:
        yield pool
    finally:
        await pool.close()


async def check_db_health(pool: AsyncConnectionPool) -> bool:
    """执行轻量 SELECT 1 探针检查 agent-db 连通性。"""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("SELECT 1")
        row = await cur.fetchone()
        return row is not None and row[0] == 1
