"""MCP 服务端点注册表与只读/受控写权限硬隔离映射。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from sre_agent.config import FaultwardSettings

ReadOnlyWorkerRole = Literal["metrics", "logs", "traces", "infra"]
MCPScope = Literal["ro", "rw"]

# 4 个只读 Worker 各自物理隔离的允许工具白名单（严禁包含任何写工具）
READONLY_TOOL_WHITELIST: dict[ReadOnlyWorkerRole, frozenset[str]] = {
    "metrics": frozenset({"query_range_anomaly", "get_service_sli_summary"}),
    "logs": frozenset({"get_error_log_clusters", "search_logs_by_trace"}),
    "traces": frozenset({"find_slow_or_error_traces", "get_trace_waterfall"}),
    "infra": frozenset(
        {
            "list_lab_containers",
            "inspect_container",
            "get_container_stats",
            "get_container_logs_tail",
        }
    ),
}

# 受控写服务白名单（仅供确定性 Python 执行节点使用，严禁暴露给任何 LLM）
WRITE_TOOL_WHITELIST: frozenset[str] = frozenset(
    {
        "restart_container",
        "start_container",
        "rollback_service",
        "flush_redis_prefix",
    }
)


class MCPEndpointConfig(BaseModel):
    """单个 streamable-http MCP 服务的连接与白名单配置。"""

    server_name: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    scope: MCPScope
    bearer_token: str = Field(..., min_length=1)
    allowed_tools: frozenset[str]


class MCPRegistry:
    """集中管理 4 个只读 MCP 端点与 1 个独立写 MCP 端点的硬隔离映射。"""

    def __init__(
        self,
        *,
        ro_endpoints: dict[ReadOnlyWorkerRole, MCPEndpointConfig],
        rw_endpoint: MCPEndpointConfig,
    ) -> None:
        self._ro_endpoints = ro_endpoints
        self._rw_endpoint = rw_endpoint

    @classmethod
    def from_settings(cls, settings: FaultwardSettings) -> MCPRegistry:
        """从集中配置中心构建标准 5 端点注册表。"""
        ro_token = settings.mcp_ro_token.get_secret_value()
        rw_token = settings.mcp_rw_token.get_secret_value()
        return cls.from_urls(
            prometheus_url=settings.prometheus_mcp_url,
            loki_url=settings.loki_mcp_url,
            tempo_url=settings.tempo_mcp_url,
            docker_ro_url=settings.docker_ops_mcp_ro_url,
            docker_rw_url=settings.docker_ops_mcp_rw_url,
            ro_token=ro_token,
            rw_token=rw_token,
        )

    @classmethod
    def from_urls(
        cls,
        *,
        prometheus_url: str = "http://localhost:8101/mcp",
        loki_url: str = "http://localhost:8102/mcp",
        tempo_url: str = "http://localhost:8103/mcp",
        docker_ro_url: str = "http://localhost:8104/mcp",
        docker_rw_url: str = "http://localhost:8105/mcp",
        ro_token: str,
        rw_token: str,
    ) -> MCPRegistry:
        """按显式 URL 与独立 RO/RW Token 构建注册表（便于测试与评测）。"""
        if not ro_token.strip() or not rw_token.strip():
            raise ValueError("MCP RO and RW tokens must be non-empty (Fail-Closed)")
        if ro_token == rw_token:
            raise ValueError("MCP_RO_TOKEN and MCP_RW_TOKEN must be distinct")

        ro_endpoints: dict[ReadOnlyWorkerRole, MCPEndpointConfig] = {
            "metrics": MCPEndpointConfig(
                server_name="prometheus-mcp",
                url=prometheus_url,
                scope="ro",
                bearer_token=ro_token,
                allowed_tools=READONLY_TOOL_WHITELIST["metrics"],
            ),
            "logs": MCPEndpointConfig(
                server_name="loki-mcp",
                url=loki_url,
                scope="ro",
                bearer_token=ro_token,
                allowed_tools=READONLY_TOOL_WHITELIST["logs"],
            ),
            "traces": MCPEndpointConfig(
                server_name="tempo-mcp",
                url=tempo_url,
                scope="ro",
                bearer_token=ro_token,
                allowed_tools=READONLY_TOOL_WHITELIST["traces"],
            ),
            "infra": MCPEndpointConfig(
                server_name="docker-ops-mcp-ro",
                url=docker_ro_url,
                scope="ro",
                bearer_token=ro_token,
                allowed_tools=READONLY_TOOL_WHITELIST["infra"],
            ),
        }
        rw_endpoint = MCPEndpointConfig(
            server_name="docker-ops-mcp-rw",
            url=docker_rw_url,
            scope="rw",
            bearer_token=rw_token,
            allowed_tools=WRITE_TOOL_WHITELIST,
        )
        return cls(ro_endpoints=ro_endpoints, rw_endpoint=rw_endpoint)

    def get_readonly_endpoint(self, worker_role: str) -> MCPEndpointConfig:
        """获取指定只读 Worker 唯一允许连接的只读 MCP 端点；非法角色直接拒绝。"""
        if worker_role not in self._ro_endpoints:
            raise PermissionError(
                f"Role '{worker_role}' is not a valid read-only worker role"
            )
        return self._ro_endpoints[worker_role]  # type: ignore[index]

    def get_write_endpoint(self) -> MCPEndpointConfig:
        """获取受控写 MCP 端点（仅供确定性执行节点调用，严禁暴露给 LLM）。"""
        return self._rw_endpoint
