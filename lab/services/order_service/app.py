"""演练靶场核心订单服务（order-service）：串联 Postgres 订单表、Redis 缓存与 payment-service。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Query
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from lab.services.common.telemetry import setup_telemetry
from lab.services.order_service.faults import register_order_faults

SERVICE_NAME = "order-service"
APP_VERSION = os.getenv("APP_VERSION", "v1-stable")
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://lab:lab@app-postgres:5432/orders_db")
REDIS_URL = os.getenv("REDIS_URL", "redis://app-redis:6379/0")
PAYMENT_SERVICE_URL = os.getenv("PAYMENT_SERVICE_URL", "http://toxiproxy:18002")
PAYMENT_TIMEOUT_SECONDS = float(os.getenv("PAYMENT_TIMEOUT_SECONDS", "2.5"))
DB_POOL_MAX_SIZE = int(os.getenv("DB_POOL_MAX_SIZE", "15"))

INIT_ORDERS_SQL = """
CREATE TABLE IF NOT EXISTS orders (
    id          BIGSERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    product_id  VARCHAR(64) NOT NULL,
    total_cents INTEGER NOT NULL,
    status      VARCHAR(32) NOT NULL DEFAULT 'pending',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_orders_user_id ON orders (user_id);
"""


class OrderCreatePayload(BaseModel):
    """创建订单入参模型。"""

    user_id: int = Field(..., ge=1)
    product_id: str = Field(..., min_length=1)
    quantity: int = Field(default=1, ge=1, le=100)


def calculate_discount_cents(unit_price_cents: int, quantity: int, version: str) -> int:
    """计算订单折后总价；v2-buggy 版本包含受控除零缺陷用于不良发布演练。"""
    subtotal = unit_price_cents * quantity
    if version == "v2-buggy":
        divisor = 0
        return subtotal // divisor
    return int(subtotal * 0.95)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """初始化业务 Postgres 连接池、Redis 客户端与下游支付 HTTP 客户端。"""
    HTTPXClientInstrumentor().instrument()
    pool = AsyncConnectionPool(
        conninfo=DATABASE_URL,
        min_size=2,
        max_size=DB_POOL_MAX_SIZE,
        timeout=3.0,
        open=False,
    )
    await pool.open(wait=True)
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(INIT_ORDERS_SQL)
        await conn.commit()

    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True, socket_timeout=1.5)
    http_client = httpx.AsyncClient(timeout=PAYMENT_TIMEOUT_SECONDS)

    app.state.db_pool = pool
    app.state.redis = redis_client
    app.state.http_client = http_client
    try:
        yield
    finally:
        await http_client.aclose()
        await redis_client.aclose()
        await pool.close()


app = FastAPI(title="Faultward Lab Order Service", version=APP_VERSION, lifespan=lifespan)
logger = setup_telemetry(
    app,
    service_name=SERVICE_NAME,
    app_version=APP_VERSION,
    disk_monitor_path="/tmp/lab_disk",
)
fault_state = register_order_faults(app)


@app.get("/health")
async def health() -> dict[str, str]:
    """订单服务健康检查（校验业务数据库连通性）。"""
    pool: AsyncConnectionPool = app.state.db_pool
    try:
        async with pool.connection(timeout=2.0) as conn, conn.cursor() as cur:
            await cur.execute("SELECT 1")
            await cur.fetchone()
    except Exception as exc:
        logger.error("健康检查失败，业务数据库不可达: %s", exc)
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ok", "service": SERVICE_NAME, "version": APP_VERSION}


async def _get_product_price_cents(redis_client: aioredis.Redis, product_id: str) -> int:
    """优先从 Redis 读取商品单价，缓存异常时记录日志并降级返回默认单价。"""
    cache_key = f"cache:product:{product_id}"
    try:
        cached = await redis_client.get(cache_key)
        if cached is not None:
            return int(cached)
        default_price = 1990
        await redis_client.set(cache_key, str(default_price), ex=300)
        return default_price
    except Exception as exc:
        logger.error("读取或写入 Redis 商品缓存失败: %s", exc)
        return 1990


@app.post("/orders", status_code=201)
async def create_order(payload: OrderCreatePayload) -> dict:
    """执行核心下单链路：查缓存 -> 算价 -> 写库 -> 调支付 -> 更新订单状态。"""
    pool: AsyncConnectionPool = app.state.db_pool
    redis_client: aioredis.Redis = app.state.redis
    http_client: httpx.AsyncClient = app.state.http_client

    unit_price = await _get_product_price_cents(redis_client, payload.product_id)
    try:
        total_cents = calculate_discount_cents(unit_price, payload.quantity, APP_VERSION)
    except Exception as exc:
        logger.exception("订单计价异常 (version=%s): %s", APP_VERSION, exc)
        raise HTTPException(status_code=500, detail=f"Pricing failed: {exc}") from exc

    try:
        async with pool.connection(timeout=2.5) as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO orders (user_id, product_id, total_cents, status)
                VALUES (%s, %s, %s, 'pending')
                RETURNING id
                """,
                (payload.user_id, payload.product_id, total_cents),
            )
            row = await cur.fetchone()
            order_id = int(row[0])
            await conn.commit()
    except Exception as exc:
        logger.error("写入订单表失败: %s", exc)
        raise HTTPException(status_code=500, detail=f"Database error: {exc}") from exc

    payment_url = f"{PAYMENT_SERVICE_URL.rstrip('/')}/charge"
    attempts = fault_state.retry_storm_attempts if fault_state.retry_storm_enabled else 1
    last_error: Exception | None = None
    pay_resp: httpx.Response | None = None
    for attempt in range(1, attempts + 1):
        try:
            pay_resp = await http_client.post(
                payment_url,
                json={"order_id": order_id, "amount_cents": total_cents},
            )
            if pay_resp.status_code < 500 and pay_resp.status_code != 429:
                break
            logger.error(
                "下游 payment-service 扣款失败 (attempt=%s/%s): status=%s",
                attempt,
                attempts,
                pay_resp.status_code,
            )
        except httpx.HTTPError as exc:
            last_error = exc
            logger.error(
                "调用下游 payment-service 异常 (attempt=%s/%s): %s", attempt, attempts, exc
            )

    if pay_resp is None:
        if isinstance(last_error, httpx.TimeoutException):
            raise HTTPException(status_code=504, detail="Payment service timeout") from last_error
        raise HTTPException(status_code=502, detail="Payment service connection error") from last_error
    if pay_resp.status_code >= 500 or pay_resp.status_code == 429:
        raise HTTPException(status_code=502, detail="Payment service rejected charge")

    try:
        async with pool.connection(timeout=2.5) as conn, conn.cursor() as cur:
            await cur.execute("UPDATE orders SET status = 'paid' WHERE id = %s", (order_id,))
            await conn.commit()
    except Exception as exc:
        logger.error("更新订单支付状态失败: %s", exc)
        raise HTTPException(status_code=500, detail="Order status update failed") from exc

    return {
        "order_id": order_id,
        "user_id": payload.user_id,
        "product_id": payload.product_id,
        "total_cents": total_cents,
        "status": "paid",
        "version": APP_VERSION,
    }


@app.get("/orders")
async def list_orders(user_id: int = Query(..., ge=1)) -> dict:
    """按用户 ID 查询最近 20 笔订单。"""
    pool: AsyncConnectionPool = app.state.db_pool
    try:
        async with pool.connection(timeout=2.5) as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, user_id, product_id, total_cents, status
                FROM orders
                WHERE user_id = %s
                ORDER BY id DESC
                LIMIT 20
                """,
                (user_id,),
            )
            rows = await cur.fetchall()
    except Exception as exc:
        logger.error("查询订单表失败: %s", exc)
        raise HTTPException(status_code=500, detail=f"Database query error: {exc}") from exc

    items = [
        {
            "order_id": r[0],
            "user_id": r[1],
            "product_id": r[2],
            "total_cents": r[3],
            "status": r[4],
        }
        for r in rows
    ]
    return {"user_id": user_id, "items": items}
