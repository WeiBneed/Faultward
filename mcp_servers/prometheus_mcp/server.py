"""prometheus-mcp (:8101) 只读 MCP 服务：提供黄金四指标、中间件异常扫描与实时告警查询。"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from mcp_servers.common.server_base import build_http_app, create_mcp_server, run_mcp_http_server
from mcp_servers.prometheus_mcp.compressor import (
    SignalSummary,
    compress_signals,
    summarize_metric_series,
)

SERVICE_NAME = "prometheus-mcp"
MAX_QUERY_SPAN_HOURS = 6
MIN_STEP_SECONDS = 5

mcp = create_mcp_server(SERVICE_NAME)


def _prometheus_base_url() -> str:
    """获取 Prometheus HTTP 基础地址。"""
    return os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")


def _parse_iso_utc(raw: str) -> datetime:
    """解析 ISO8601 时间字符串并统一转为 UTC。"""
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _validate_window(start: str, end: str) -> tuple[datetime, datetime, datetime, datetime]:
    """校验查询时间窗不超过 6 小时，并自动推导向前 15 分钟的基线窗。"""
    start_dt = _parse_iso_utc(start)
    end_dt = _parse_iso_utc(end)
    if end_dt <= start_dt:
        raise ValueError("参数 end 必须晚于 start")
    if (end_dt - start_dt) > timedelta(hours=MAX_QUERY_SPAN_HOURS):
        raise ValueError(f"单次查询时间跨度不得超过 {MAX_QUERY_SPAN_HOURS} 小时")
    base_start = start_dt - timedelta(minutes=15)
    return base_start, start_dt, start_dt, end_dt


async def _query_range_points(
    client: httpx.AsyncClient,
    promql: str,
    start_dt: datetime,
    end_dt: datetime,
    step_seconds: int = 5,
) -> list[tuple[float, float]]:
    """通过 HTTP GET 查询 Prometheus range 接口并提取第一条序列的 (ts, value) 列表。"""
    step = max(step_seconds, MIN_STEP_SECONDS)
    resp = await client.get(
        f"{_prometheus_base_url()}/api/v1/query_range",
        params={
            "query": promql,
            "start": f"{start_dt.timestamp():.3f}",
            "end": f"{end_dt.timestamp():.3f}",
            "step": f"{step}s",
        },
    )
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("data", {}).get("result", [])
    if not results:
        return []
    values = results[0].get("values", [])
    points: list[tuple[float, float]] = []
    for ts, val in values:
        try:
            points.append((float(ts), float(val)))
        except (TypeError, ValueError):
            continue
    return points


async def _evaluate_queries(
    queries: dict[str, str],
    start: str,
    end: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[SignalSummary], list[str], list[str]]:
    """批量执行基线窗与故障窗查询并生成 SignalSummary 列表。"""
    base_start, base_end, inc_start, inc_end = _validate_window(start, end)
    summaries: list[SignalSummary] = []

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=10.0)
    try:
        for metric_name, promql in queries.items():
            base_pts = await _query_range_points(http_client, promql, base_start, base_end)
            inc_pts = await _query_range_points(http_client, promql, inc_start, inc_end)
            summaries.append(summarize_metric_series(metric_name, base_pts, inc_pts))
    finally:
        if owns_client:
            await http_client.aclose()

    inc_win = [inc_start.isoformat().replace("+00:00", "Z"), inc_end.isoformat().replace("+00:00", "Z")]
    base_win = [base_start.isoformat().replace("+00:00", "Z"), base_end.isoformat().replace("+00:00", "Z")]
    return summaries, inc_win, base_win


@mcp.tool()
async def get_service_golden_signals(service: str, start: str, end: str) -> dict[str, Any]:
    """查询目标微服务的黄金四指标与资源水位，返回基线对比后的 Z-score 异常摘要。"""
    queries = {
        "qps": f'sum(rate(http_requests_total{{service="{service}"}}[30s]))',
        "error_rate_5xx_ratio": (
            f'sum(rate(http_requests_total{{service="{service}",status=~"5.."}}[30s])) '
            f'/ clamp_min(sum(rate(http_requests_total{{service="{service}"}}[30s])), 0.001)'
        ),
        "latency_p99_seconds": (
            f'histogram_quantile(0.99, sum by (le) '
            f'(rate(http_request_duration_seconds_bucket{{service="{service}"}}[30s])))'
        ),
        "process_memory_rss_mb": f'app_process_memory_rss_bytes{{service="{service}"}} / (1024 * 1024)',
        "process_cpu_percent": f'app_process_cpu_percent{{service="{service}"}}',
        "active_requests": f'app_active_requests{{service="{service}"}}',
        "target_up": f'up{{service="{service}"}}',
    }
    summaries, inc_win, base_win = await _evaluate_queries(queries, start, end)
    signals, collapsed = compress_signals(summaries, top_k=8)
    return {
        "service": service,
        "incident_window": inc_win,
        "baseline_window": base_win,
        "signals": signals,
        "normal_signals_collapsed": collapsed,
    }


@mcp.tool()
async def detect_metric_anomalies(service: str, start: str, end: str) -> dict[str, Any]:
    """扫描关联中间件（Postgres/Redis/磁盘）的导出指标，返回 Top-8 异常序列摘要。"""
    queries = {
        "pg_up": "pg_up",
        "pg_active_connections": "sum(pg_stat_activity_count)",
        "redis_up": "redis_up",
        "redis_memory_ratio": "redis_memory_used_bytes / clamp_min(redis_memory_max_bytes, 1)",
        "redis_miss_rate": "rate(redis_keyspace_misses_total[30s])",
        "disk_free_mb": f'app_disk_free_bytes{{service="{service}"}} / (1024 * 1024)',
    }
    summaries, inc_win, base_win = await _evaluate_queries(queries, start, end)
    signals, collapsed = compress_signals(summaries, top_k=8)
    return {
        "service": service,
        "incident_window": inc_win,
        "baseline_window": base_win,
        "signals": signals,
        "normal_signals_collapsed": collapsed,
    }


@mcp.tool()
async def list_firing_alerts() -> dict[str, Any]:
    """查询 Prometheus 当前实时处于 firing 状态的告警列表。"""
    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.get(f"{_prometheus_base_url()}/api/v1/alerts")
        resp.raise_for_status()
        raw_alerts = resp.json().get("data", {}).get("alerts", [])

    firing = [
        {
            "alertname": a.get("labels", {}).get("alertname", ""),
            "service": a.get("labels", {}).get("service", ""),
            "severity": a.get("labels", {}).get("severity", ""),
            "state": a.get("state", ""),
            "active_at": a.get("activeAt", ""),
        }
        for a in raw_alerts
        if a.get("state") == "firing"
    ]
    return {"firing_count": len(firing), "alerts": firing}


def create_app():
    """构建带 RO Bearer 鉴权的 ASGI 应用实例。"""
    return build_http_app(mcp, service_name=SERVICE_NAME, scope="ro")


def main() -> None:
    """以独立 streamable-http 服务启动 prometheus-mcp (:8101)。"""
    port = int(os.getenv("PROMETHEUS_MCP_PORT", "8101"))
    run_mcp_http_server(mcp, service_name=SERVICE_NAME, scope="ro", port=port)


if __name__ == "__main__":
    main()
