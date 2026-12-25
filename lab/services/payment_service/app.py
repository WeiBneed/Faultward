"""演练靶场下游支付服务（payment-service）：模拟扣款与支付响应。"""

from __future__ import annotations

import os
import secrets

from fastapi import FastAPI
from pydantic import BaseModel, Field

from lab.services.common.telemetry import setup_telemetry
from lab.services.payment_service.faults import (
    maybe_apply_payment_fault,
    register_payment_faults,
)

SERVICE_NAME = "payment-service"
APP_VERSION = os.getenv("APP_VERSION", "v1-stable")

app = FastAPI(title="Faultward Lab Payment Service", version=APP_VERSION)
logger = setup_telemetry(app, service_name=SERVICE_NAME, app_version=APP_VERSION)
fault_state = register_payment_faults(app)


class ChargeRequest(BaseModel):
    """支付扣款请求体。"""

    order_id: int = Field(..., ge=1)
    amount_cents: int = Field(..., ge=1)


@app.get("/health")
async def health() -> dict[str, str]:
    """支付服务健康检查探针。"""
    return {"status": "ok", "service": SERVICE_NAME, "version": APP_VERSION}


@app.post("/charge")
async def charge(payload: ChargeRequest) -> dict[str, object]:
    """处理订单扣款并返回支付流水号。"""
    await maybe_apply_payment_fault(fault_state)
    payment_id = f"pay_{secrets.token_hex(6)}"
    logger.info("支付扣款成功: order_id=%s amount_cents=%s", payload.order_id, payload.amount_cents)
    return {
        "payment_id": payment_id,
        "order_id": payload.order_id,
        "amount_cents": payload.amount_cents,
        "status": "approved",
        "version": APP_VERSION,
    }
