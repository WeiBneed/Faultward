"""Faultward FastAPI 控制面应用工厂与 lifespan 生命周期管理（:8080）。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from psycopg_pool import AsyncConnectionPool

from sre_agent.api.recovery import LifecycleCoordinator
from sre_agent.api.routes import health, incidents, webhooks
from sre_agent.db.incidents_repo import IncidentRepository


def create_app(
    *,
    pool: AsyncConnectionPool,
    graph: Any,
    api_key: str,
    webhook_secret: str,
    ticket_secret: str,
    enable_background_reaper: bool = True,
    reaper_interval_seconds: float = 60.0,
) -> FastAPI:
    """构建并配置完整的 Faultward 控制面 FastAPI 应用实例。"""
    repo = IncidentRepository(pool)
    coordinator = LifecycleCoordinator(pool=pool, repo=repo, graph=graph)

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        reaper_task: asyncio.Task[None] | None = None
        await coordinator.recover_on_startup()
        if enable_background_reaper:
            reaper_task = asyncio.create_task(
                coordinator.run_expiry_reaper_loop(interval_seconds=reaper_interval_seconds)
            )
        try:
            yield
        finally:
            if reaper_task is not None:
                reaper_task.cancel()
            await coordinator.wait_all_tasks(timeout=5.0)

    app = FastAPI(title="Faultward Control Plane", version="0.4.0", lifespan=_lifespan)
    app.state.pool = pool
    app.state.repo = repo
    app.state.coordinator = coordinator
    app.state.api_key = api_key
    app.state.webhook_secret = webhook_secret
    app.state.ticket_secret = ticket_secret

    app.include_router(health.router)
    app.include_router(webhooks.router)
    app.include_router(incidents.router)
    return app
