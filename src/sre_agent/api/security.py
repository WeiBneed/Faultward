"""FastAPI 控制面 Fail-Closed 鉴权依赖（X-API-Key 与 Webhook Bearer Token）。"""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request, status


def _constant_time_equal(provided: str | None, expected: str | None) -> bool:
    """常量时间比对密钥；任意一方为空一律返回 False（Fail-Closed）。"""
    if not expected or not expected.strip() or not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


async def verify_api_key(request: Request) -> None:
    """校验管理 API 请求头 X-API-Key。"""
    expected: str | None = getattr(request.app.state, "api_key", None)
    provided = request.headers.get("X-API-Key")
    if not _constant_time_equal(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": "ERR_UNAUTHORIZED", "message": "Invalid or missing X-API-Key"},
        )


async def verify_webhook_bearer(request: Request) -> None:
    """校验 Alertmanager Webhook 的 Authorization: Bearer <WEBHOOK_SECRET>。"""
    expected: str | None = getattr(request.app.state, "webhook_secret", None)
    auth_header = request.headers.get("Authorization", "")
    provided: str | None = None
    if auth_header.startswith("Bearer "):
        provided = auth_header[7:]
    if not _constant_time_equal(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "ERR_WEBHOOK_UNAUTHORIZED",
                "message": "Invalid or missing Webhook Bearer token",
            },
        )
