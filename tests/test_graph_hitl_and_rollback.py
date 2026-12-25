"""T3.5 验收测试：AsyncPostgresSaver 断点挂起恢复、PreCheck 外部恢复与可补偿自动 Rollback。"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from typing import Any

import httpx
import pytest
from langgraph.types import Command
from psycopg_pool import AsyncConnectionPool

from sre_agent.db.pool import resolve_agent_db_dsn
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
        ro_token="ro-token-t35",
        rw_token="rw-token-t35",
    )


def _initial_state(incident_id: str) -> IncidentState:
    return {
        "incident_id": incident_id,
        "alert_payload": {
            "alerts": [
                {
                    "startsAt": "2026-12-25T10:00:00Z",
                    "labels": {"service": "order-service", "severity": "critical"},
                }
            ]
        },
        "affected_services": ["order-service"],
        "incident_window": ("", ""),
        "baseline_window": ("", ""),
        "evidence": [],
        "worker_sources_completed": [],
        "worker_errors": [],
        "retry_count": 0,
        "hypotheses": [],
        "remediation_plan": None,
        "approval_decision": None,
        "pre_check_result": None,
        "execution_result": None,
        "verification_result": None,
        "rollback_result": None,
        "status": "triaging",
    }


class _FixedReasoner:
    def __init__(self, root_cause_id: str) -> None:
        self._root_cause_id = root_cause_id

    async def reason(
        self, *, evidence: list[EvidenceItem], state: IncidentState
    ) -> list[RootCauseHypothesis]:
        return [
            RootCauseHypothesis(
                rank=1,
                root_cause_id=self._root_cause_id,
                service="order-service",
                category="deploy" if "deploy" in self._root_cause_id else "resource",
                description="Mock verified root cause",
                confidence=0.92,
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
                        "anomaly_score": 0.85,
                    }
                },
            },
        )

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_hitl_postgres_checkpoint_resume_and_precheck_resolved_externally() -> None:
    """验证真实 AsyncPostgresSaver 挂起 -> Command(resume) 恢复 -> PreCheck 外部恢复跳过写操作。"""
    write_calls: list[dict[str, Any]] = []
    thread_id = f"inc_t35_ext_{uuid.uuid4().hex[:6]}"
    config = {"configurable": {"thread_id": thread_id}}

    # AsyncPostgresSaver.setup() 需要 autocommit=True 连接池
    async with (
        AsyncConnectionPool(
            conninfo=resolve_agent_db_dsn(),
            min_size=1,
            max_size=4,
            kwargs={"autocommit": True},
        ) as pool,
        httpx.AsyncClient(transport=_make_mock_transport(write_calls)) as client,
    ):
        checkpointer = await create_postgres_checkpointer(pool)
        adapter = MCPToolAdapter(_make_registry(), http_client=client)

        async def _always_healthy(_svc: str) -> bool:
            return True

        app = build_incident_graph(
            adapter=adapter,
            reasoner=_FixedReasoner("deploy/bad_release_regression"),
            health_probe=_always_healthy,
            checkpointer=checkpointer,
            verify_probe_interval_seconds=0.0,
        )

        # 1. 运行至 HITL_Approval 自动挂起
        await app.ainvoke(_initial_state(thread_id), config=config)
        snapshot = await app.aget_state(config)
        assert snapshot.next == ("HITL_Approval",)

        # 2. 通过 Command(resume) 批准恢复 -> PreCheck 检测到已健康 -> resolved_externally
        final = await app.ainvoke(
            Command(
                resume={
                    "approved": True,
                    "approver": "sre_admin",
                    "ticket": {"ticket_id": "tkt_exec_01", "ticket_purpose": "execute"},
                }
            ),
            config=config,
        )
        assert final["status"] == "resolved_externally"
        assert write_calls == []  # 跳过写操作，零写入


@pytest.mark.asyncio
async def test_compensatable_verify_failure_triggers_automatic_rollback() -> None:
    """验证 rollback_service 验证失败后自动携带 compensate 票据回滚至 rolled_back。"""
    write_calls: list[dict[str, Any]] = []
    thread_id = f"inc_t35_rb_{uuid.uuid4().hex[:6]}"
    config = {"configurable": {"thread_id": thread_id}}

    async with (
        AsyncConnectionPool(
            conninfo=resolve_agent_db_dsn(),
            min_size=1,
            max_size=4,
            kwargs={"autocommit": True},
        ) as pool,
        httpx.AsyncClient(transport=_make_mock_transport(write_calls)) as client,
    ):
        checkpointer = await create_postgres_checkpointer(pool)
        adapter = MCPToolAdapter(_make_registry(), http_client=client)

        async def _always_unhealthy(_svc: str) -> bool:
            return False

        app = build_incident_graph(
            adapter=adapter,
            reasoner=_FixedReasoner("deploy/bad_release_regression"),
            health_probe=_always_unhealthy,
            checkpointer=checkpointer,
            verify_probe_count=3,
            verify_probe_interval_seconds=0.0,
        )

        await app.ainvoke(_initial_state(thread_id), config=config)
        final = await app.ainvoke(
            Command(
                resume={
                    "approved": True,
                    "approver": "sre_admin",
                    "ticket": {"ticket_id": "tkt_exec_02", "ticket_purpose": "execute"},
                    "compensate_ticket": {
                        "ticket_id": "tkt_comp_02",
                        "ticket_purpose": "compensate",
                    },
                }
            ),
            config=config,
        )
        assert final["status"] == "rolled_back"
        assert len(write_calls) == 2
        assert write_calls[0]["args"]["target_version"] == "v1"
        assert write_calls[0]["args"]["ticket"]["ticket_purpose"] == "execute"
        assert write_calls[1]["args"]["target_version"] == "previous"
        assert write_calls[1]["args"]["ticket"]["ticket_purpose"] == "compensate"


@pytest.mark.asyncio
async def test_non_compensatable_failure_escalates_and_reject_converges() -> None:
    """验证不可补偿动作失败直接 escalated，以及拒绝审批收敛至 rejected。"""
    write_calls: list[dict[str, Any]] = []
    t_esc = f"inc_t35_esc_{uuid.uuid4().hex[:6]}"
    t_rej = f"inc_t35_rej_{uuid.uuid4().hex[:6]}"

    async with (
        AsyncConnectionPool(
            conninfo=resolve_agent_db_dsn(),
            min_size=1,
            max_size=4,
            kwargs={"autocommit": True},
        ) as pool,
        httpx.AsyncClient(transport=_make_mock_transport(write_calls)) as client,
    ):
        checkpointer = await create_postgres_checkpointer(pool)
        adapter = MCPToolAdapter(_make_registry(), http_client=client)

        async def _always_unhealthy(_svc: str) -> bool:
            return False

        app = build_incident_graph(
            adapter=adapter,
            reasoner=_FixedReasoner("resource/oom_kill"),  # restart_container: is_compensatable=False
            health_probe=_always_unhealthy,
            checkpointer=checkpointer,
            verify_probe_interval_seconds=0.0,
        )

        # 1. 不可补偿动作探针失败 -> 直接 escalated（仅 1 次写调用，不触发 Rollback）
        cfg_esc = {"configurable": {"thread_id": t_esc}}
        await app.ainvoke(_initial_state(t_esc), config=cfg_esc)
        final_esc = await app.ainvoke(
            Command(
                resume={
                    "approved": True,
                    "approver": "sre_admin",
                    "ticket": {"ticket_id": "tkt_exec_03", "ticket_purpose": "execute"},
                }
            ),
            config=cfg_esc,
        )
        assert final_esc["status"] == "escalated"
        assert len(write_calls) == 1

        # 2. 拒绝审批 -> rejected 收敛 Checkpoint（next 为空）
        cfg_rej = {"configurable": {"thread_id": t_rej}}
        await app.ainvoke(_initial_state(t_rej), config=cfg_rej)
        final_rej = await app.ainvoke(
            Command(resume={"approved": False, "approver": "sre_admin"}),
            config=cfg_rej,
        )
        assert final_rej["status"] == "rejected"
        snap_rej = await app.aget_state(cfg_rej)
        assert snap_rej.next == ()
