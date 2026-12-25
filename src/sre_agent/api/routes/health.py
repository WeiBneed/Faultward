"""健康检查与 Prometheus /metrics 暴露路由（免鉴权）。"""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from sre_agent.api.recovery import LifecycleCoordinator
from sre_agent.db.pool import check_db_health

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check(request: Request) -> dict[str, object]:
    """控制面与独立 agent-db 连通性探针。"""
    db_ok = await check_db_health(request.app.state.pool)
    return {"status": "ok" if db_ok else "degraded", "agent_db": db_ok}


@router.get("/metrics")
async def prometheus_metrics(request: Request) -> Response:
    """暴露控制面运行态 Prometheus 指标（活跃图协程数等）。"""
    coordinator: LifecycleCoordinator = request.app.state.coordinator
    active_count = len(coordinator.active_threads)
    body = (
        "# HELP faultward_active_graph_threads Number of active LangGraph incident threads\n"
        "# TYPE faultward_active_graph_threads gauge\n"
        f"faultward_active_graph_threads {active_count}\n"
    )
    return Response(content=body, media_type="text/plain; version=0.0.4; charset=utf-8")
