"""演练靶场入口网关（api-gateway）：对外暴露下单/查单接口并转发至 order-service。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Query
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from pydantic import BaseModel, Field

from lab.services.api_gateway.faults import (
    maybe_apply_gateway_fault,
    register_gateway_faults,
)
from lab.services.common.telemetry import setup_telemetry

SERVICE_NAME = "api-gateway"
APP_VERSION = os.getenv("APP_VERSION", "v1-stable")
ORDER_SERVICE_URL = os.getenv("ORDER_SERVICE_URL", "http://order-service:8001")
UPSTREAM_TIMEOUT_SECONDS = float(os.getenv("UPSTREAM_TIMEOUT_SECONDS", "5.0"))


class CreateOrderRequest(BaseModel):
    """客户端下单请求体。"""

    user_id: int = Field(..., ge=1)
    product_id: str = Field(..., min_length=1)
    quantity: int = Field(default=1, ge=1, le=100)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """管理下游 HTTPX 异步连接池生命周期并挂载 OTel 链路透传。"""
    HTTPXClientInstrumentor().instrument()
    async with httpx.AsyncClient(timeout=UPSTREAM_TIMEOUT_SECONDS) as client:
        app.state.http_client = client
        yield


app = FastAPI(title="Faultward Lab API Gateway", version=APP_VERSION, lifespan=lifespan)
logger = setup_telemetry(app, service_name=SERVICE_NAME, app_version=APP_VERSION)
fault_state = register_gateway_faults(app)


@app.get("/health")
async def health() -> dict[str, str]:
    """网关自身存活探针。"""
    return {"status": "ok", "service": SERVICE_NAME, "version": APP_VERSION}


@app.post("/orders", status_code=201)
async def create_order(payload: CreateOrderRequest) -> dict:
    """转发下单请求至下游 order-service，统一映射超时与连接异常。"""
    await maybe_apply_gateway_fault(fault_state)
    client: httpx.AsyncClient = app.state.http_client
    target_url = f"{ORDER_SERVICE_URL.rstrip('/')}/orders"
    try:
        resp = await client.post(target_url, json=payload.model_dump())
    except httpx.TimeoutException as exc:
        logger.error("调用下游 order-service 超时: %s", exc)
        raise HTTPException(status_code=504, detail="Upstream order-service timeout") from exc
    except httpx.HTTPError as exc:
        logger.error("调用下游 order-service 连接失败: %s", exc)
        raise HTTPException(status_code=502, detail="Upstream order-service unreachable") from exc

    if resp.status_code >= 500:
        logger.error("下游 order-service 返回 5xx: status=%s", resp.status_code)
        raise HTTPException(status_code=502, detail="Upstream order-service error")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json()


@app.get("/orders")
async def list_orders(user_id: int = Query(..., ge=1)) -> dict:
    """按用户 ID 转发订单查询请求至 order-service。"""
    client: httpx.AsyncClient = app.state.http_client
    target_url = f"{ORDER_SERVICE_URL.rstrip('/')}/orders"
    try:
        resp = await client.get(target_url, params={"user_id": user_id})
    except httpx.TimeoutException as exc:
        logger.error("查询下游 order-service 超时: %s", exc)
        raise HTTPException(status_code=504, detail="Upstream order-service timeout") from exc
    except httpx.HTTPError as exc:
        logger.error("查询下游 order-service 连接失败: %s", exc)
        raise HTTPException(status_code=502, detail="Upstream order-service unreachable") from exc

    if resp.status_code >= 500:
        logger.error("查询下游 order-service 返回 5xx: status=%s", resp.status_code)
        raise HTTPException(status_code=502, detail="Upstream order-service error")
    return resp.json()
