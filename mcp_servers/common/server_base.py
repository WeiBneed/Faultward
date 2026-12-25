"""官方 MCP Python SDK (MCPServer) 的统一 streamable-http 启动基座。"""

from __future__ import annotations

import uvicorn
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_servers.common.auth import ASGIApp, BearerAuthMiddleware, MCPScope, resolve_mcp_token


def create_mcp_server(name: str) -> MCPServer:
    """创建标准官方 MCPServer 实例（mcp 2.x）。"""
    return MCPServer(name)


def build_http_app(
    server: MCPServer,
    *,
    service_name: str,
    scope: MCPScope,
    expected_token: str | None = None,
) -> ASGIApp:
    """为 MCPServer 挂载 /health 探针、导出 streamable-http (/mcp) 并包裹 Bearer 鉴权中间件。"""

    @server.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": service_name, "scope": scope})

    # stateless_http=True + json_response=True：无状态单请求 JSON 响应，便于多 Worker 并发与测试
    starlette_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        host="0.0.0.0",
    )
    token = expected_token if expected_token is not None else resolve_mcp_token(scope)
    return BearerAuthMiddleware(starlette_app, expected_token=token, exempt_paths={"/health"})


def run_mcp_http_server(
    server: MCPServer,
    *,
    service_name: str,
    scope: MCPScope,
    port: int,
    host: str = "0.0.0.0",
) -> None:
    """以 uvicorn 启动独立的 streamable-http MCP 服务。"""
    app = build_http_app(server, service_name=service_name, scope=scope)
    uvicorn.run(app, host=host, port=port, log_level="info")
