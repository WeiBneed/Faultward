"""MCP HTTP 服务层的 Fail-Closed Bearer Token 鉴权 ASGI 中间件。"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Awaitable, Callable
from typing import Any, Literal

ASGIApp = Callable[[dict[str, Any], Callable[..., Awaitable[Any]], Callable[..., Awaitable[Any]]], Awaitable[None]]
MCPScope = Literal["ro", "rw"]


def resolve_mcp_token(scope: MCPScope) -> str:
    """按权限域从环境变量读取对应的 MCP 鉴权密钥（RO 与 RW 物理分离）。"""
    env_key = "MCP_RO_TOKEN" if scope == "ro" else "MCP_RW_TOKEN"
    return os.getenv(env_key, "").strip()


class BearerAuthMiddleware:
    """纯 ASGI 层 Bearer 鉴权中间件：严格 Fail-Closed，放行指定健康探针路径。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        expected_token: str,
        exempt_paths: set[str] | None = None,
    ) -> None:
        self._app = app
        self._expected_token = expected_token.strip()
        self._exempt_paths = exempt_paths or {"/health"}

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[Any]],
        send: Callable[..., Awaitable[Any]],
    ) -> None:
        # 非 HTTP 协议（如 lifespan 生命周期事件）直接透传给内层应用
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in self._exempt_paths:
            await self._app(scope, receive, send)
            return

        # Fail-Closed：服务端未配置密钥时一律拒绝
        if not self._expected_token:
            await self._send_unauthorized(send, "MCP server token not configured (Fail-Closed)")
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        auth_bytes = headers.get(b"authorization", b"")
        auth_header = auth_bytes.decode("latin-1").strip()
        if not auth_header.startswith("Bearer "):
            await self._send_unauthorized(send, "Missing or malformed Authorization Bearer header")
            return

        provided_token = auth_header[7:].strip()
        if not hmac.compare_digest(provided_token, self._expected_token):
            await self._send_unauthorized(send, "Invalid MCP Bearer token")
            return

        await self._app(scope, receive, send)

    @staticmethod
    async def _send_unauthorized(send: Callable[..., Awaitable[Any]], message: str) -> None:
        """返回标准 401 JSON 错误响应。"""
        body = json.dumps(
            {"code": "ERR_UNAUTHORIZED", "message": message},
            ensure_ascii=False,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
