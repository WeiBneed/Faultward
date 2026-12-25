"""tempo-mcp (:8103) 只读 MCP 服务：提供慢/错调用链检索与 Span 独占耗时瀑布摘要。"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import httpx

from mcp_servers.common.server_base import build_http_app, create_mcp_server, run_mcp_http_server
from mcp_servers.tempo_mcp.waterfall import build_trace_waterfall

SERVICE_NAME = "tempo-mcp"
MAX_TRACE_LIMIT = 5

mcp = create_mcp_server(SERVICE_NAME)


def _tempo_base_url() -> str:
    """获取 Grafana Tempo HTTP 基础地址。"""
    return os.getenv("TEMPO_URL", "http://localhost:3200").rstrip("/")


def _to_unix_sec(iso_ts: str) -> int:
    """将 ISO8601 时间戳转为 Tempo 搜索接口所需的秒级 Unix 整数。"""
    dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    dt_utc = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    return int(dt_utc.timestamp())


@mcp.tool()
async def find_slow_or_error_traces(
    service: str,
    start: str,
    end: str,
    min_duration_ms: int = 500,
    limit: int = 5,
) -> dict[str, Any]:
    """检索故障窗内涉及目标服务的慢请求或异常 Trace 摘要列表（最多 5 条）。"""
    safe_limit = min(max(limit, 1), MAX_TRACE_LIMIT)
    params = {
        "tags": f"service.name={service.strip()}",
        "start": str(_to_unix_sec(start)),
        "end": str(_to_unix_sec(end)),
        "minDuration": f"{max(min_duration_ms, 0)}ms",
        "limit": str(safe_limit),
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{_tempo_base_url()}/api/search", params=params)
        resp.raise_for_status()
        raw_traces = resp.json().get("traces", [])

    summaries = [
        {
            "trace_id": t.get("traceID", ""),
            "root_service": t.get("rootServiceName", ""),
            "root_operation": t.get("rootTraceName", ""),
            "start_time_unix_nano": t.get("startTimeUnixNano", ""),
            "duration_ms": round(float(t.get("durationMs", 0.0)), 2),
        }
        for t in raw_traces[:safe_limit]
    ]
    return {"service": service.strip(), "traces": summaries}


@mcp.tool()
async def get_trace_waterfall(trace_id: str) -> dict[str, Any]:
    """拉取指定 trace_id 的完整 OTLP Span 树并压缩为带独占耗时占比的瀑布摘要。"""
    clean_id = trace_id.strip()
    if len(clean_id) < 8:
        raise ValueError("trace_id 格式非法")
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{_tempo_base_url()}/api/traces/{clean_id}")
        resp.raise_for_status()
        payload = resp.json()
    return build_trace_waterfall(clean_id, payload)


def create_app():
    """构建带 RO Bearer 鉴权的 ASGI 应用实例。"""
    return build_http_app(mcp, service_name=SERVICE_NAME, scope="ro")


def main() -> None:
    """以独立 streamable-http 服务启动 tempo-mcp (:8103)。"""
    port = int(os.getenv("TEMPO_MCP_PORT", "8103"))
    run_mcp_http_server(mcp, service_name=SERVICE_NAME, scope="ro", port=port)


if __name__ == "__main__":
    main()
