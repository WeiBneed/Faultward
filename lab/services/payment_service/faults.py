"""payment-service 受控故障注入开关（仅 LAB_FAULT_INJECTION_ENABLED=true 时挂载）。"""

from __future__ import annotations

import asyncio
import os
import random
from dataclasses import dataclass

from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, Field


@dataclass
class PaymentFaultState:
    """支付服务进程内故障开关状态。"""

    rate_limit_ratio: float = 0.0
    delay_ms: int = 0


class RateLimitRequest(BaseModel):
    """下游限流与延迟故障注入参数。"""

    ratio: float = Field(default=0.2, ge=0.0, le=1.0)
    delay_ms: int = Field(default=0, ge=0, le=10000)


def is_fault_injection_enabled() -> bool:
    """检查环境变量是否显式开启了实验靶场故障注入模式。"""
    return os.getenv("LAB_FAULT_INJECTION_ENABLED", "false").lower() == "true"


def register_payment_faults(app: FastAPI) -> PaymentFaultState:
    """初始化支付服务故障状态；仅在开启注入开关时注册 /debug/fault/* 路由。"""
    state = PaymentFaultState()
    app.state.faults = state

    if not is_fault_injection_enabled():
        return state

    router = APIRouter(prefix="/debug/fault", tags=["lab-faults"])

    @router.post("/rate-limit")
    async def enable_rate_limit(payload: RateLimitRequest) -> dict[str, object]:
        state.rate_limit_ratio = payload.ratio
        state.delay_ms = payload.delay_ms
        return {
            "fault": "rate-limit",
            "ratio": state.rate_limit_ratio,
            "delay_ms": state.delay_ms,
        }

    @router.post("/reset")
    async def reset_faults() -> dict[str, str]:
        state.rate_limit_ratio = 0.0
        state.delay_ms = 0
        return {"status": "reset", "service": "payment-service"}

    app.include_router(router)
    return state


async def maybe_apply_payment_fault(state: PaymentFaultState) -> None:
    """按配置注入下游延迟或 429 限流异常（用于 F15 重试风暴演练）。"""
    if state.delay_ms > 0:
        await asyncio.sleep(state.delay_ms / 1000.0)
    if state.rate_limit_ratio > 0 and random.random() < state.rate_limit_ratio:
        raise HTTPException(status_code=429, detail="RateLimitExceeded: payment-service throttled")
