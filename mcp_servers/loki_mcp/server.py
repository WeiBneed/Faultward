"""loki-mcp (:8102) 只读 MCP 服务：提供无状态 Drain3 错误日志聚类与按 trace_id 跨服务日志检索。"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import httpx

from mcp_servers.common.server_base import build_http_app, create_mcp_server, run_mcp_http_server
from mcp_servers.loki_mcp.clustering import MAX_SAMPLE_CHARS, cluster_log_entries
from sre_agent.security.redaction import redact_text

SERVICE_NAME = "loki-mcp"
MAX_LOKI_LIMIT = 500
MAX_TRACE_LOG_LINES = 30

mcp = create_mcp_server(SERVICE_NAME)


def _loki_base_url() -> str:
    """获取 Loki HTTP 基础地址。"""
    return os.getenv("LOKI_URL", "http://localhost:3100").rstrip("/")


def _to_ns(iso_ts: str) -> str:
    """将 ISO8601 时间戳转换为 Loki 接口所需的纳秒级字符串。"""
    dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    dt_utc = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    return str(int(dt_utc.timestamp() * 1_000_000_000))


def _parse_loki_streams(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """解析 Loki query_range 返回的 streams 结构，提取结构化日志条目。"""
    entries: list[dict[str, Any]] = []
    for stream in payload.get("data", {}).get("result", []):
        labels = stream.get("stream", {})
        default_service = labels.get("service", "")
        default_level = labels.get("level", "INFO")
        for _ns_ts, raw_line in stream.get("values", []):
            try:
                parsed = json.loads(raw_line)
                entries.append(
                    {
                        "ts": parsed.get("ts", ""),
                        "service": parsed.get("service", default_service),
                        "level": parsed.get("level", default_level),
                        "trace_id": parsed.get("trace_id", ""),
                        "msg": parsed.get("msg", raw_line),
                    }
                )
            except json.JSONDecodeError:
                entries.append(
                    {
                        "ts": "",
                        "service": default_service,
                        "level": default_level,
                        "trace_id": "",
                        "msg": raw_line,
                    }
                )
    return entries


async def _query_loki_range(
    logql: str,
    start: str,
    end: str,
    *,
    limit: int = MAX_LOKI_LIMIT,
) -> list[dict[str, Any]]:
    """通过 HTTP GET 查询 Loki 日志流范围接口。"""
    safe_limit = min(max(limit, 1), MAX_LOKI_LIMIT)
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{_loki_base_url()}/loki/api/v1/query_range",
            params={
                "query": logql,
                "start": _to_ns(start),
                "end": _to_ns(end),
                "limit": safe_limit,
                "direction": "backward",
            },
        )
        resp.raise_for_status()
        return _parse_loki_streams(resp.json())


@mcp.tool()
async def get_error_log_clusters(
    service: str,
    start: str,
    end: str,
    top_n: int = 10,
) -> dict[str, Any]:
    """拉取目标服务在故障窗内的日志，经脱敏与无状态 Drain3 聚类后返回 Top-N 模板摘要。"""
    if not service or not service.strip():
        raise ValueError("必须指定 service 标签以防全表扫描")
    safe_top_n = min(max(top_n, 1), 20)
    logql = f'{{service="{service.strip()}"}}'
    entries = await _query_loki_range(logql, start, end, limit=MAX_LOKI_LIMIT)
    total_matched, clusters = cluster_log_entries(entries, top_n=safe_top_n)
    return {
        "service": service.strip(),
        "total_matched_lines": total_matched,
        "clusters": clusters,
    }


@mcp.tool()
async def search_logs_by_trace(trace_id: str, start: str, end: str) -> dict[str, Any]:
    """按 trace_id 跨所有业务服务检索单次调用链的脱敏日志（最多 30 行）。"""
    clean_trace = trace_id.strip()
    if len(clean_trace) < 8:
        raise ValueError("trace_id 长度过短，拒绝宽泛检索")
    logql = f'{{job="faultward-lab"}} |= "{clean_trace}"'
    entries = await _query_loki_range(logql, start, end, limit=MAX_TRACE_LOG_LINES)
    sanitized = [
        {
            "ts": e.get("ts", ""),
            "service": e.get("service", ""),
            "level": e.get("level", ""),
            "msg": redact_text(str(e.get("msg", "")))[:MAX_SAMPLE_CHARS],
        }
        for e in entries[:MAX_TRACE_LOG_LINES]
    ]
    return {"trace_id": clean_trace, "entries": sanitized}


def create_app():
    """构建带 RO Bearer 鉴权的 ASGI 应用实例。"""
    return build_http_app(mcp, service_name=SERVICE_NAME, scope="ro")


def main() -> None:
    """以独立 streamable-http 服务启动 loki-mcp (:8102)。"""
    port = int(os.getenv("LOKI_MCP_PORT", "8102"))
    run_mcp_http_server(mcp, service_name=SERVICE_NAME, scope="ro", port=port)


if __name__ == "__main__":
    main()
