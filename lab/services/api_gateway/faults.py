"""api-gateway 受控故障注入开关（仅 LAB_FAULT_INJECTION_ENABLED=true 时挂载）。"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass

from fastapi import APIRouter, FastAPI
from pydantic import BaseModel, Field


@dataclass
class GatewayFaultState:
    """网关进程内故障开关状态。"""

    block_io_seconds: float = 0.0


class BlockIORequest(BaseModel):
    """网关慢阻塞故障注入参数。"""

    seconds: float = Field(default=3.0, ge=0.0, le=30.0)


def is_fault_injection_enabled() -> bool:
    """检查环境变量是否显式开启了实验靶场故障注入模式。"""
    return os.getenv("LAB_FAULT_INJECTION_ENABLED", "false").lower() == "true"


def register_gateway_faults(app: FastAPI) -> GatewayFaultState:
    """初始化网关故障状态；仅在开启注入开关时注册 /debug/fault/* 路由。"""
    state = GatewayFaultState()
    app.state.faults = state

    if not is_fault_injection_enabled():
        return state

    router = APIRouter(prefix="/debug/fault", tags=["lab-faults"])

    @router.post("/block-io")
    async def enable_block_io(payload: BlockIORequest) -> dict[str, object]:
        state.block_io_seconds = payload.seconds
        return {"fault": "block-io", "seconds": state.block_io_seconds}

    @router.post("/reset")
    async def reset_faults() -> dict[str, str]:
        state.block_io_seconds = 0.0
        return {"status": "reset", "service": "api-gateway"}

    app.include_router(router)
    return state


async def maybe_apply_gateway_fault(state: GatewayFaultState) -> None:
    """在请求入口按需注入阻塞延迟（用于 F03 工作池耗尽演练）。"""
    if state.block_io_seconds > 0:
        await asyncio.sleep(state.block_io_seconds)
