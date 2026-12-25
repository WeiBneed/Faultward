"""生命周期与崩溃恢复协调器：异步图调度、只读态启动续跑、写边界安全升级与 60s 过期回收。"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from langgraph.types import Command
from psycopg_pool import AsyncConnectionPool

from sre_agent.db.incidents_repo import IncidentRepository
from sre_agent.graph.state import RECOVERABLE_READONLY_STATUSES, IncidentState

logger = logging.getLogger(__name__)


class LifecycleCoordinator:
    """管理进程内后台图任务、启动期崩溃恢复与审批超期定时回收。"""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool,
        repo: IncidentRepository,
        graph: Any,
    ) -> None:
        self._pool = pool
        self._repo = repo
        self._graph = graph
        self.active_threads: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()

    def _track_task(self, thread_id: str, coro: Any) -> asyncio.Task[Any]:
        """登记进程内运行态 thread_id 并在任务结束时自动清理，防止并发重复执行。"""
        self.active_threads.add(thread_id)

        async def _wrapper() -> None:
            try:
                await coro
            except Exception:
                logger.exception("Background graph task failed for thread_id=%s", thread_id)
            finally:
                self.active_threads.discard(thread_id)

        task = asyncio.create_task(_wrapper())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def schedule_graph_run(
        self, incident_id: str, initial_state: IncidentState
    ) -> asyncio.Task[Any] | None:
        """异步拉起新工单的 LangGraph 诊断任务。"""
        if incident_id in self.active_threads:
            return None
        config = {"configurable": {"thread_id": incident_id}}
        return self._track_task(
            incident_id,
            self._graph.ainvoke(initial_state, config=config),
        )

    def schedule_graph_resume(
        self, incident_id: str, resume_payload: dict[str, Any]
    ) -> asyncio.Task[Any] | None:
        """异步通过 Command(resume=...) 恢复挂起在 HITL_Approval 的工单。"""
        if incident_id in self.active_threads:
            return None
        config = {"configurable": {"thread_id": incident_id}}
        return self._track_task(
            incident_id,
            self._graph.ainvoke(Command(resume=resume_payload), config=config),
        )

    def schedule_readonly_continuation(self, incident_id: str) -> asyncio.Task[Any] | None:
        """对中断在纯只读阶段的工单从 Checkpoint 续跑（ainvoke(None)）。"""
        if incident_id in self.active_threads:
            return None
        config = {"configurable": {"thread_id": incident_id}}
        return self._track_task(
            incident_id,
            self._graph.ainvoke(None, config=config),
        )

    async def recover_on_startup(
        self,
        *,
        stale_seconds: int = 60,
        max_readonly_age_minutes: int = 10,
    ) -> dict[str, list[str]]:
        """启动崩溃恢复扫描：
        - executing（写执行边界）：严禁自动重跑写节点，一律安全置为 escalated；
        - triaging / investigating / verifying（纯只读阶段）：<10m 自动续跑，超时置 escalated。
        """
        now = datetime.now(UTC)
        stale_cutoff = now - timedelta(seconds=stale_seconds)
        readonly_cutoff = now - timedelta(minutes=max_readonly_age_minutes)

        resumed_ids: list[str] = []
        escalated_ids: list[str] = []

        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT incident_id, status, created_at
                FROM incidents
                WHERE status IN ('triaging', 'investigating', 'verifying', 'executing')
                  AND updated_at < %s
                ORDER BY updated_at ASC
                """,
                (stale_cutoff,),
            )
            rows = await cur.fetchall()

            for inc_id, status, created_at in rows:
                if inc_id in self.active_threads:
                    continue

                # 1. 写边界 executing：严禁自动重跑，强制安全升级至 escalated
                if status == "executing":
                    await self._escalate_in_tx(
                        cur, inc_id, reason="interrupted_during_execution"
                    )
                    escalated_ids.append(inc_id)
                    continue

                # 2. 纯只读阶段：10 分钟内自动续跑，超过 10 分钟升级人工
                if status in RECOVERABLE_READONLY_STATUSES:
                    if created_at >= readonly_cutoff:
                        self.schedule_readonly_continuation(inc_id)
                        resumed_ids.append(inc_id)
                    else:
                        await self._escalate_in_tx(
                            cur, inc_id, reason="readonly_recovery_timeout"
                        )
                        escalated_ids.append(inc_id)

            await conn.commit()

        return {"resumed": resumed_ids, "escalated": escalated_ids}

    async def run_expiry_reaper_loop(self, *, interval_seconds: float = 60.0) -> None:
        """后台常驻协程：每 60 秒回收已过 expires_at 的 awaiting_approval 工单。"""
        while True:
            try:
                await self._repo.reap_expired_approvals()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error while reaping expired approvals")
            await asyncio.sleep(interval_seconds)

    async def wait_all_tasks(self, timeout: float = 5.0) -> None:
        """等待当前后台图任务收尾（用于测试与优雅停机）。"""
        if not self._tasks:
            return
        await asyncio.wait(list(self._tasks), timeout=timeout)

    @staticmethod
    async def _escalate_in_tx(cur: Any, incident_id: str, *, reason: str) -> None:
        await cur.execute(
            """
            UPDATE incidents
            SET status = 'escalated', updated_at = NOW()
            WHERE incident_id = %s
            """,
            (incident_id,),
        )
        await cur.execute(
            """
            INSERT INTO audit_logs (incident_id, node_name, event_type, payload, latency_ms)
            VALUES (%s, 'StartupRecovery', 'recovery', %s::jsonb, 0)
            """,
            (incident_id, json.dumps({"reason": reason}, ensure_ascii=False)),
        )
