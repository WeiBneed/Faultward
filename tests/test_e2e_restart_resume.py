"""T3.7 端到端验收测试：审批挂起期跨进程重启恢复 & R01 验证失败自动回滚。"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from psycopg_pool import AsyncConnectionPool

from sre_agent.api.main import create_app
from sre_agent.db.pool import open_async_pool, resolve_agent_db_dsn
from sre_agent.graph.builder import build_incident_graph, create_postgres_checkpointer
from sre_agent.graph.state import EvidenceItem, IncidentState, RootCauseHypothesis
from sre_agent.mcp_client.adapter import MCPToolAdapter
from sre_agent.mcp_client.registry import MCPRegistry

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _make_registry() -> MCPRegistry:
    return MCPRegistry.from_urls(
        prometheus_url="http://mcp-prom.local/mcp",
        loki_url="http://mcp-loki.local/mcp",
        tempo_url="http://mcp-tempo.local/mcp",
        docker_ro_url="http://mcp-docker-ro.local/mcp",
        docker_rw_url="http://mcp-docker-rw.local/mcp",
        ro_token="ro-token-t37",
        rw_token="rw-token-t37",
    )


class _DeployRegressionReasoner:
    async def reason(
        self, *, evidence: list[EvidenceItem], state: IncidentState
    ) -> list[RootCauseHypothesis]:
        return [
            RootCauseHypothesis(
                rank=1,
                root_cause_id="deploy/bad_release_regression",
                service="order-service",
                category="deploy",
                description="Bad release v2-buggy introduced 5xx spike",
                confidence=0.94,
                cited_evidence_ids=[evidence[0].evidence_id],
            )
        ]


def _make_mock_transport(write_calls: list[dict[str, Any]]) -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool_name = body["params"]["name"]
        args = body["params"]["arguments"]
        if "docker-rw" in str(request.url):
            write_calls.append({"tool": tool_name, "args": args})
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "structuredContent": {
                        "ok": True,
                        "tool": tool_name,
                        "service": "order-service",
                        "summary": f"ok from {tool_name}",
                        "anomaly_score": 0.9,
                    }
                },
            },
        )

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_e2e_restart_during_hitl_approval_resumes_cleanly() -> None:
    """实测：工单挂起在 HITL_Approval 后彻底重建 FastAPI 实例，批准后无缝从 Checkpoint 恢复至 resolved。"""
    write_calls: list[dict[str, Any]] = []
    created_ids: list[str] = []
    probe_state = {"healthy": False}

    async def _health_probe(_svc: str) -> bool:
        return probe_state["healthy"]

    async with (
        open_async_pool() as app_pool,
        AsyncConnectionPool(
            conninfo=resolve_agent_db_dsn(),
            min_size=1,
            max_size=4,
            kwargs={"autocommit": True},
        ) as cp_pool,
        httpx.AsyncClient(transport=_make_mock_transport(write_calls)) as mcp_client,
    ):
        checkpointer = await create_postgres_checkpointer(cp_pool)
        adapter = MCPToolAdapter(_make_registry(), http_client=mcp_client)

        try:
            # --- 阶段 1：启动 FastAPI 实例 #1，接入告警并跑至 HITL_Approval 挂起 ---
            graph_1 = build_incident_graph(
                adapter=adapter,
                reasoner=_DeployRegressionReasoner(),
                health_probe=_health_probe,
                checkpointer=checkpointer,
                verify_probe_interval_seconds=0.0,
            )
            app_1 = create_app(
                pool=app_pool,
                graph=graph_1,
                api_key="api-key-t37",
                webhook_secret="wh-secret-t37",
                ticket_secret="tkt-secret-t37",
                enable_background_reaper=False,
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_1), base_url="http://test"
            ) as client_1:
                r = await client_1.post(
                    "/api/v1/webhooks/alertmanager",
                    headers={"Authorization": "Bearer wh-secret-t37"},
                    json={
                        "alerts": [
                            {
                                "status": "firing",
                                "fingerprint": "fp_t37_restart_01",
                                "startsAt": "2026-12-26T01:00:00Z",
                                "labels": {"service": "order-service", "severity": "critical"},
                            }
                        ]
                    },
                )
                assert r.status_code == 200
                inc_id = r.json()["results"][0]["incident_id"]
                created_ids.append(inc_id)

                await app_1.state.coordinator.wait_all_tasks()

                # 将挂起态同步写入 incidents 视图表（模拟 RemediationPlan 落库）
                snap = await graph_1.aget_state({"configurable": {"thread_id": inc_id}})
                assert snap.next == ("HITL_Approval",)
                await app_1.state.repo.sync_from_state(
                    snap.values,
                    node_name="RemediationPlan",
                    event_type="verify",
                    expires_at=datetime.now(UTC) + timedelta(minutes=15),
                )

            # --- 阶段 2：模拟 FastAPI 进程重启，构建全新实例 #2 ---
            del app_1, graph_1

            # 模拟执行回滚后服务恢复健康
            async def _probe_after_exec(_svc: str) -> bool:
                return len(write_calls) >= 1

            async def _sync_terminal(st: IncidentState, node_name: str) -> None:
                await app_2.state.repo.sync_from_state(
                    st, node_name=node_name, event_type="execute"
                )

            graph_2 = build_incident_graph(
                adapter=adapter,
                reasoner=_DeployRegressionReasoner(),
                health_probe=_probe_after_exec,
                checkpointer=checkpointer,
                verify_probe_interval_seconds=0.0,
                on_terminal=_sync_terminal,
            )
            app_2 = create_app(
                pool=app_pool,
                graph=graph_2,
                api_key="api-key-t37",
                webhook_secret="wh-secret-t37",
                ticket_secret="tkt-secret-t37",
                enable_background_reaper=False,
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_2), base_url="http://test"
            ) as client_2:
                resp = await client_2.post(
                    f"/api/v1/incidents/{inc_id}/approve",
                    headers={"X-API-Key": "api-key-t37"},
                    json={"approver": "sre_oncall", "comment": "resume after restart"},
                )
                assert resp.status_code == 202
                await app_2.state.coordinator.wait_all_tasks()

                detail = await client_2.get(
                    f"/api/v1/incidents/{inc_id}",
                    headers={"X-API-Key": "api-key-t37"},
                )
                assert detail.status_code == 200
                assert detail.json()["status"] == "resolved"
                assert len(write_calls) == 1
        finally:
            if created_ids:
                async with app_pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM incidents WHERE incident_id = ANY(%s)",
                        (created_ids,),
                    )
                    await conn.commit()


@pytest.mark.asyncio
async def test_e2e_r01_rollback_drill_auto_compensates() -> None:
    """实测 R01 演练：批准 rollback_service 后健康探针持续失败，自动携带 compensate 票据回滚至 rolled_back。"""
    write_calls: list[dict[str, Any]] = []
    created_ids: list[str] = []

    async def _always_unhealthy(_svc: str) -> bool:
        return False

    async with (
        open_async_pool() as app_pool,
        AsyncConnectionPool(
            conninfo=resolve_agent_db_dsn(),
            min_size=1,
            max_size=4,
            kwargs={"autocommit": True},
        ) as cp_pool,
        httpx.AsyncClient(transport=_make_mock_transport(write_calls)) as mcp_client,
    ):
        checkpointer = await create_postgres_checkpointer(cp_pool)
        adapter = MCPToolAdapter(_make_registry(), http_client=mcp_client)

        async def _sync_terminal(st: IncidentState, node_name: str) -> None:
            await app.state.repo.sync_from_state(st, node_name=node_name, event_type="rollback")

        graph = build_incident_graph(
            adapter=adapter,
            reasoner=_DeployRegressionReasoner(),
            health_probe=_always_unhealthy,
            checkpointer=checkpointer,
            verify_probe_count=3,
            verify_probe_interval_seconds=0.0,
            on_terminal=_sync_terminal,
        )
        app = create_app(
            pool=app_pool,
            graph=graph,
            api_key="api-key-t37",
            webhook_secret="wh-secret-t37",
            ticket_secret="tkt-secret-t37",
            enable_background_reaper=False,
        )

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                r = await client.post(
                    "/api/v1/webhooks/alertmanager",
                    headers={"Authorization": "Bearer wh-secret-t37"},
                    json={
                        "alerts": [
                            {
                                "status": "firing",
                                "fingerprint": "fp_t37_r01_drill",
                                "startsAt": "2026-12-26T01:10:00Z",
                                "labels": {"service": "order-service", "severity": "critical"},
                            }
                        ]
                    },
                )
                inc_id = r.json()["results"][0]["incident_id"]
                created_ids.append(inc_id)
                await app.state.coordinator.wait_all_tasks()

                snap = await graph.aget_state({"configurable": {"thread_id": inc_id}})
                await app.state.repo.sync_from_state(
                    snap.values,
                    node_name="RemediationPlan",
                    event_type="verify",
                    expires_at=datetime.now(UTC) + timedelta(minutes=15),
                )

                resp = await client.post(
                    f"/api/v1/incidents/{inc_id}/approve",
                    headers={"X-API-Key": "api-key-t37"},
                    json={"approver": "sre_oncall", "comment": "R01 drill"},
                )
                assert resp.status_code == 202
                await app.state.coordinator.wait_all_tasks()

                detail = await client.get(
                    f"/api/v1/incidents/{inc_id}",
                    headers={"X-API-Key": "api-key-t37"},
                )
                assert detail.json()["status"] == "rolled_back"
                assert len(write_calls) == 2
                assert write_calls[0]["args"]["ticket"]["ticket_purpose"] == "execute"
                assert write_calls[1]["args"]["ticket"]["ticket_purpose"] == "compensate"
                assert write_calls[1]["args"]["target_version"] == "previous"
        finally:
            if created_ids:
                async with app_pool.connection() as conn, conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM incidents WHERE incident_id = ANY(%s)",
                        (created_ids,),
                    )
                    await conn.commit()
