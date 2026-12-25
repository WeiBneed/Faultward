"""演练靶场异步稳态压测器（loadgen）：维持 10~15 RPS 读写混合下单流量。"""

from __future__ import annotations

import asyncio
import logging
import os
import random

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [loadgen] %(message)s")
logger = logging.getLogger("faultward.lab.loadgen")

TARGET_URL = os.getenv("LOADGEN_TARGET_URL", "http://api-gateway:8000").rstrip("/")
TARGET_RPS = float(os.getenv("LOADGEN_RPS", "10"))
CONCURRENCY = int(os.getenv("LOADGEN_CONCURRENCY", "4"))
PRODUCTS = ("sku-keyboard", "sku-monitor", "sku-headset", "sku-mouse", "sku-dock")


async def _send_one_request(client: httpx.AsyncClient) -> None:
    """随机发送一笔写单（POST /orders）或查单（GET /orders）请求。"""
    user_id = random.randint(1, 500)
    try:
        if random.random() < 0.7:
            await client.post(
                f"{TARGET_URL}/orders",
                json={
                    "user_id": user_id,
                    "product_id": random.choice(PRODUCTS),
                    "quantity": random.randint(1, 3),
                },
            )
        else:
            await client.get(f"{TARGET_URL}/orders", params={"user_id": user_id})
    except httpx.HTTPError:
        # 故障注入期间允许超时/断连，压测器保持稳态运行不崩溃
        pass


async def _worker_loop(worker_id: int, client: httpx.AsyncClient, interval_sec: float) -> None:
    """单个压测协程循环，按固定节拍发送请求。"""
    logger.info("压测协程 #%s 启动: target=%s interval=%.3fs", worker_id, TARGET_URL, interval_sec)
    while True:
        await _send_one_request(client)
        await asyncio.sleep(interval_sec)


async def run_loadgen() -> None:
    """启动并发稳态压测循环。"""
    per_worker_rps = max(TARGET_RPS / max(CONCURRENCY, 1), 0.5)
    interval_sec = 1.0 / per_worker_rps
    async with httpx.AsyncClient(timeout=5.0) as client:
        tasks = [
            asyncio.create_task(_worker_loop(idx + 1, client, interval_sec))
            for idx in range(CONCURRENCY)
        ]
        await asyncio.gather(*tasks)


def main() -> None:
    """CLI 入口。"""
    asyncio.run(run_loadgen())


if __name__ == "__main__":
    main()
