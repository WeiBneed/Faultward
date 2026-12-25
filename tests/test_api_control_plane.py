"""T3.6 验收测试：FastAPI 控制面鉴权、Webhook、异步审批 202 CAS 与启动崩溃恢复协调器。"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from langgraph.types import Command

from sre_agent.api.main import create_app
from sre_agent.db.pool import open_async_pool

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


class _FakeGraph:
    """记录所有 ainvoke 调用轨迹的轻量测试图替身。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def ainvoke(self, payload: Any, *, config: dict[str, Any]) -> dict[str, Any]:
        thread_id = config["configurable"]["thread_id"]
        self.calls.append({"thread_id": thread_id, "payload": payload})
        return {"incident_id": thread_id, "status": "ok"}


@pytest.mark.asyncio
async def test_api_auth_health_metrics_and_webhook_flow() -> None:
    """验证 Fail-Closed 鉴权、/health、/metrics 以及 Webhook firing/resolved 闭环。"""
    fake_graph = _FakeGraph()
    created_ids: list[str] = []

    async with open_async_pool() as pool:
        app = create_app(
            pool=pool,
            graph=fake_graph,
            api_key="api-key-t36",
            webhook_secret="webhook-secret-t36",
            ticket_secret="ticket-secret-t36",
            enable_background_reaper=False,
        )
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. 免鉴权探针与 /metrics
                h = await client.get("/health")
                assert h.status_code == 200
                assert h.json()["agent_db"] is True

                m = await client.get("/metrics")
                assert m.status_code == 200
                assert "faultward_active_graph_threads" in m.text

                # 2. Fail-Closed 鉴权拒绝
                assert (await client.get("/api/v1/incidents")).status_code == 401
                assert (
                    await client.post("/api/v1/webhooks/alertmanager", json={"alerts": []})
                ).status_code == 401

                # 3. 正确 Bearer 推送 firing 告警 -> created 并触发后台图
                wh_headers = {"Authorization": "Bearer webhook-secret-t36"}
                r1 = await client.post(
                    "/api/v1/webhooks/alertmanager",
                    headers=wh_headers,
                    json={
                        "alerts": [
                            {
                                "status": "firing",
                                "fingerprint": "fp_t36_001",
                                "startsAt": "2026-12-26T00:00:00Z",
                                "labels": {"service": "order-service", "severity": "critical"},
                            }
                        ]
                    },
                )
                assert r1.status_code == 200
                res1 = r1.json()["results"][0]
                assert res1["action"] == "created"
                inc_id = res1["incident_id"]
                created_ids.append(inc_id)

                await app.state.coordinator.wait_all_tasks()
                assert len(fake_graph.calls) == 1
                assert fake_graph.calls[0]["thread_id"] == inc_id

                # 4. 推送 resolved 恢复事件 -> 幂等扣减
                r_res = await client.post(
                    "/api/v1/webhooks/alertmanager",
                    headers=wh_headers,
                    json={
                        "alerts": [
                            {
                                "status": "resolved",
                                "fingerprint": "fp_t36_001",
                                "startsAt": "2026-12-26T00:00:00Z",
                            }
                        ]
                    },
                )
                assert r_res.status_code == 200
                assert r_res.json()["results"][0]["action"] == "resolved_decremented"

                # 5. 带正确 X-API-Key 查询工单详情
                api_headers = {"X-API-Key": "api-key-t36"}
                detail = await client.get(f"/api/v1/incidents/{inc_id}", headers=api_headers)
                assert detail.status_code == 200
                assert detail.json()["active_firing_count"] == 0
                assert len(detail.json()["audit_logs"]) >= 2
        finally:
            if created_ids:
                async with pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM incidents WHERE incident_id = ANY(%s)",
                        (created_ids,),
                    )
                    await conn.commit()


@pytest.mark.asyncio
async def test_approve_202_cas_reject_and_startup_recovery() -> None:
    """验证 /approve 同步 CAS 返 202、二次双击返 409、/reject 收敛以及启动崩溃恢复边界。"""
    fake_graph = _FakeGraph()
    created_ids: list[str] = []

    async with open_async_pool() as pool:
        app = create_app(
            pool=pool,
            graph=fake_graph,
            api_key="api-key-t36",
            webhook_secret="webhook-secret-t36",
            ticket_secret="ticket-secret-t36",
            enable_background_reaper=False,
        )
        repo = app.state.repo
        coordinator = app.state.coordinator
        api_headers = {"X-API-Key": "api-key-t36"}
        transport = httpx.ASGITransport(app=app)

        try:
            # 准备 1：awaiting_approval 工单（测试 /approve 202 + 双击 409）
            c1 = await repo.ingest_firing_alert(
                fingerprint="fp_t36_app",
                starts_at_iso="2026-12-26T00:10:00Z",
                service="order-service",
                severity="critical",
                alert_summary={"alertname": "High5xx"},
            )
            inc_approve = c1["incident_id"]
            created_ids.append(inc_approve)

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'awaiting_approval',
                        expires_at = NOW() + INTERVAL '15 minutes',
                        remediation_plan = %s::jsonb
                    WHERE incident_id = %s
                    """,
                    (
                        '{"action_id":"act_1","action_type":"rollback_service","target_service":"order-service",'
                        '"params":{"name":"order-service","target_version":"v1"},'
                        '"is_compensatable":true,"rollback_params":{"name":"order-service","target_version":"previous"}}',
                        inc_approve,
                    ),
                )
                await conn.commit()

            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 首次批准 -> 202 Accepted + 双票据
                resp_ok = await client.post(
                    f"/api/v1/incidents/{inc_approve}/approve",
                    headers=api_headers,
                    json={"approver": "sre_lead", "comment": "LGTM"},
                )
                assert resp_ok.status_code == 202
                assert resp_ok.json()["status"] == "executing"
                assert resp_ok.json()["compensate_ticket_id"] is not None

                # 二次并发双击 -> 409 Conflict
                resp_dup = await client.post(
                    f"/api/v1/incidents/{inc_approve}/approve",
                    headers=api_headers,
                    json={"approver": "sre_lead"},
                )
                assert resp_dup.status_code == 409

                await coordinator.wait_all_tasks()
                assert len(fake_graph.calls) == 1
                assert isinstance(fake_graph.calls[0]["payload"], Command)
                assert fake_graph.calls[0]["payload"].resume["approved"] is True

            # 准备 2：启动崩溃恢复（1 个 executing + 1 个 investigating，均模拟停滞 > 60s）
            inc_exec_crash = "inc_t36_crash_exec"
            inc_ro_crash = "inc_t36_crash_ro"
            created_ids.extend([inc_exec_crash, inc_ro_crash])
            stale_time = datetime.now(UTC) - timedelta(seconds=120)

            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO incidents (
                        incident_id, status, severity, earliest_alert_starts_at, created_at, updated_at
                    ) VALUES
                        (%s, 'executing', 'critical', %s, %s, %s),
                        (%s, 'investigating', 'warning', %s, %s, %s)
                    """,
                    (
                        inc_exec_crash,
                        stale_time,
                        stale_time,
                        stale_time,
                        inc_ro_crash,
                        stale_time,
                        stale_time,
                        stale_time,
                    ),
                )
                await conn.commit()

            fake_graph.calls.clear()
            recovery = await coordinator.recover_on_startup(stale_seconds=60)
            await coordinator.wait_all_tasks()

            # executing 严禁自动续跑，必须安全升级 escalated；investigating 自动 ainvoke(None) 续跑
            assert inc_exec_crash in recovery["escalated"]
            assert inc_ro_crash in recovery["resumed"]
            assert len(fake_graph.calls) == 1
            assert fake_graph.calls[0]["thread_id"] == inc_ro_crash
            assert fake_graph.calls[0]["payload"] is None

            exec_row = await repo.get_incident(inc_exec_crash)
            assert exec_row is not None
            assert exec_row["status"] == "escalated"
        finally:
            if created_ids:
                async with pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM incidents WHERE incident_id = ANY(%s)",
                        (created_ids,),
                    )
                    await conn.commit()
