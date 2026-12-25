"""order-service 受控故障注入开关（仅 LAB_FAULT_INJECTION_ENABLED=true 时挂载）。"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from pydantic import BaseModel, Field


@dataclass
class OrderFaultState:
    """订单服务进程内故障开关状态。"""

    mem_leak_chunks: list[bytearray] = field(default_factory=list)
    mem_leak_task: asyncio.Task[None] | None = None
    cpu_stop_event: threading.Event = field(default_factory=threading.Event)
    cpu_threads: list[threading.Thread] = field(default_factory=list)
    leaked_db_conns: list[Any] = field(default_factory=list)
    retry_storm_enabled: bool = False
    retry_storm_attempts: int = 5


class MemLeakRequest(BaseModel):
    """内存泄漏故障参数（F01）。"""

    mb_per_sec: int = Field(default=20, ge=1, le=128)
    max_mb: int = Field(default=320, ge=16, le=512)


class CpuBurnRequest(BaseModel):
    """CPU 打满故障参数（F02）。"""

    workers: int = Field(default=2, ge=1, le=8)
    sec: int = Field(default=120, ge=1, le=300)


class DbPoolLeakRequest(BaseModel):
    """数据库连接池泄漏参数（F05）。"""

    connections: int = Field(default=15, ge=1, le=50)
    hold_seconds: int = Field(default=180, ge=1, le=600)


class RetryStormRequest(BaseModel):
    """无退避重试风暴参数（F15）。"""

    enabled: bool = True
    attempts: int = Field(default=5, ge=1, le=10)


class DiskFillRequest(BaseModel):
    """临时盘写满参数（F04）。"""

    target_dir: str = Field(default="/tmp/lab_disk")
    size_mb: int = Field(default=16, ge=1, le=64)


def is_fault_injection_enabled() -> bool:
    """检查环境变量是否显式开启了实验靶场故障注入模式。"""
    return os.getenv("LAB_FAULT_INJECTION_ENABLED", "false").lower() == "true"


def _burn_cpu_worker(stop_event: threading.Event, deadline: float) -> None:
    """在后台线程中执行纯计算循环以拉高 CPU 利用率。"""
    x = 0
    while not stop_event.is_set() and time.monotonic() < deadline:
        x = (x + 1) % 1_000_007


def register_order_faults(app: FastAPI) -> OrderFaultState:
    """初始化订单服务故障状态；仅在开启注入开关时注册 /debug/fault/* 路由。"""
    state = OrderFaultState()
    app.state.faults = state

    if not is_fault_injection_enabled():
        return state

    router = APIRouter(prefix="/debug/fault", tags=["lab-faults"])

    @router.post("/mem-leak")
    async def trigger_mem_leak(payload: MemLeakRequest) -> dict[str, object]:
        async def _allocate() -> None:
            allocated = 0
            while allocated < payload.max_mb:
                state.mem_leak_chunks.append(bytearray(payload.mb_per_sec * 1024 * 1024))
                allocated += payload.mb_per_sec
                await asyncio.sleep(1.0)

        if state.mem_leak_task is None or state.mem_leak_task.done():
            state.mem_leak_task = asyncio.create_task(_allocate())
        return {"fault": "mem-leak", "mb_per_sec": payload.mb_per_sec, "max_mb": payload.max_mb}

    @router.post("/cpu-burn")
    async def trigger_cpu_burn(payload: CpuBurnRequest) -> dict[str, object]:
        state.cpu_stop_event.clear()
        deadline = time.monotonic() + payload.sec
        for _ in range(payload.workers):
            t = threading.Thread(
                target=_burn_cpu_worker,
                args=(state.cpu_stop_event, deadline),
                daemon=True,
            )
            t.start()
            state.cpu_threads.append(t)
        return {"fault": "cpu-burn", "workers": payload.workers, "sec": payload.sec}

    @router.post("/db-pool-leak")
    async def trigger_db_pool_leak(payload: DbPoolLeakRequest) -> dict[str, object]:
        pool = getattr(app.state, "db_pool", None)
        leaked = 0
        if pool is not None:
            for _ in range(payload.connections):
                try:
                    conn = await pool.getconn(timeout=1.0)
                    state.leaked_db_conns.append(conn)
                    leaked += 1
                except Exception:
                    break
        return {"fault": "db-pool-leak", "leaked_connections": leaked}

    @router.post("/retry-storm")
    async def trigger_retry_storm(payload: RetryStormRequest) -> dict[str, object]:
        state.retry_storm_enabled = payload.enabled
        state.retry_storm_attempts = payload.attempts
        return {
            "fault": "retry-storm",
            "enabled": state.retry_storm_enabled,
            "attempts": state.retry_storm_attempts,
        }

    @router.post("/disk-fill")
    async def trigger_disk_fill(payload: DiskFillRequest) -> dict[str, object]:
        target = Path(payload.target_dir)
        target.mkdir(parents=True, exist_ok=True)
        filler = target / "fault_filler.bin"
        written_mb = 0
        try:
            with filler.open("wb") as fp:
                chunk = b"0" * (1024 * 1024)
                for _ in range(payload.size_mb):
                    fp.write(chunk)
                    fp.flush()
                    written_mb += 1
        except OSError:
            pass
        return {"fault": "disk-fill", "written_mb": written_mb}

    @router.post("/reset")
    async def reset_faults() -> dict[str, str]:
        if state.mem_leak_task is not None and not state.mem_leak_task.done():
            state.mem_leak_task.cancel()
        state.mem_leak_chunks.clear()
        state.cpu_stop_event.set()
        state.cpu_threads.clear()
        state.retry_storm_enabled = False

        pool = getattr(app.state, "db_pool", None)
        while state.leaked_db_conns:
            conn = state.leaked_db_conns.pop()
            if pool is not None:
                await pool.putconn(conn)

        filler = Path("/tmp/lab_disk/fault_filler.bin")
        if filler.exists():
            filler.unlink(missing_ok=True)

        return {"status": "reset", "service": "order-service"}

    app.include_router(router)
    return state
