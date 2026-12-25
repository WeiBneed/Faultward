"""T3.3 验收测试：Triage 分诊时间窗锚定、Send 4 路并行扇出、超时与单路异常隔离。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from langgraph.graph import END, START, StateGraph

from sre_agent.graph.nodes.triage import fan_out_workers, triage_node
from sre_agent.graph.nodes.workers import build_worker_nodes
from sre_agent.graph.state import IncidentState
from sre_agent.mcp_client.adapter import MCPToolAdapter
from sre_agent.mcp_client.registry import MCPRegistry, ReadOnlyWorkerRole


def _make_registry() -> MCPRegistry:
    return MCPRegistry.from_urls(
        prometheus_url="http://mcp-prom.local/mcp",
        loki_url="http://mcp-loki.local/mcp",
        tempo_url="http://mcp-tempo.local/mcp",
        docker_ro_url="http://mcp-docker-ro.local/mcp",
        docker_rw_url="http://mcp-docker-rw.local/mcp",
        ro_token="ro-token-t33",
        rw_token="rw-token-t33",
    )


def _initial_state() -> IncidentState:
    return {
        "incident_id": "inc_20261225_t33001",
        "alert_payload": {
            "alerts": [
                {
                    "startsAt": "2026-12-25T10:00:00Z",
                    "labels": {"service": "order-service", "severity": "critical"},
                }
            ]
        },
        "affected_services": [],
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


@pytest.mark.asyncio
async def test_triage_window_anchoring_and_send_fanout() -> None:
    """验证 Triage 正确锚定 [t0-5m, t0+2m] 与 [t0-20m, t0-5m]，并生成 4 个 Send 对象。"""
    state = _initial_state()
    updated = await triage_node(state)
    assert updated["status"] == "investigating"
    assert updated["affected_services"] == ["order-service"]
    assert updated["incident_window"] == ("2026-12-25T09:55:00Z", "2026-12-25T10:02:00Z")
    assert updated["baseline_window"] == ("2026-12-25T09:40:00Z", "2026-12-25T09:55:00Z")

    merged_state = {**state, **updated}
    sends = fan_out_workers(merged_state)  # type: ignore[arg-type]
    assert len(sends) == 4
    assert {s.node for s in sends} == {
        "MetricsWorker",
        "LogsWorker",
        "TracesWorker",
        "InfraWorker",
    }


@pytest.mark.asyncio
async def test_four_workers_parallel_fanout_in_langgraph() -> None:
    """验证 4 路只读 Worker 在 LangGraph StateGraph 中并行扇出并聚合确定性证据卡片。"""

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tool_name = body["params"]["name"]
        structured: dict[str, Any] = {
            "service": "order-service",
            "summary": f"Mock output from {tool_name}",
            "anomaly_score": 0.85,
            "first_breach_ts": "2026-12-25T10:00:05Z",
        }
        if tool_name == "find_slow_or_error_traces":
            structured["traces"] = [{"trace_id": "trace_abc123"}]
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": structured}},
        )

    transport = httpx.MockTransport(_mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = MCPToolAdapter(_make_registry(), http_client=client)
        worker_nodes = build_worker_nodes(adapter, timeout_seconds=5.0, max_turns=3)

        graph = StateGraph(IncidentState)
        graph.add_node("Triage", triage_node)
        for name, fn in worker_nodes.items():
            graph.add_node(name, fn)
            graph.add_edge(name, END)

        graph.add_edge(START, "Triage")
        graph.add_conditional_edges(
            "Triage",
            fan_out_workers,
            ["MetricsWorker", "LogsWorker", "TracesWorker", "InfraWorker"],
        )
        app = graph.compile()
        final_state = await app.ainvoke(_initial_state())

    assert set(final_state["worker_sources_completed"]) == {
        "prometheus",
        "loki",
        "tempo",
        "docker",
    }
    assert final_state["worker_errors"] == []
    evidence_ids = {item.evidence_id for item in final_state["evidence"]}
    assert "E-MET-01" in evidence_ids
    assert "E-LOG-01" in evidence_ids
    assert "E-TRC-01" in evidence_ids
    assert "E-TRC-02" in evidence_ids  # 自动跟进 get_trace_waterfall
    assert "E-DOC-01" in evidence_ids


@pytest.mark.asyncio
async def test_worker_fault_isolation_timeout_and_max_turns() -> None:
    """验证单路异常与超时不崩主图，且 Worker 严格遵守 max_turns=3 上限。"""

    class _FaultyPlanner:
        async def plan_next_call(
            self,
            *,
            role: ReadOnlyWorkerRole,
            worker_input: dict[str, Any],
            history: list[dict[str, Any]],
            allowed_tools: frozenset[str],
        ) -> tuple[str, dict[str, Any]] | None:
            if role == "logs":
                raise RuntimeError("loki backend exploded")
            if role == "traces":
                await asyncio.sleep(0.2)  # 故意超过 0.05s 超时阈值
                return ("find_slow_or_error_traces", {"service": "order-service"})
            if role == "metrics":
                # 故意无限返回工具调用，验证 max_turns=3 硬停止
                return ("get_service_sli_summary", {"service": "order-service"})
            if role == "infra" and len(history) == 0:
                return ("list_lab_containers", {})
            return None

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"structuredContent": {"summary": "ok", "anomaly_score": 0.7}},
            },
        )

    transport = httpx.MockTransport(_mock_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        adapter = MCPToolAdapter(_make_registry(), http_client=client)
        worker_nodes = build_worker_nodes(
            adapter,
            planner=_FaultyPlanner(),
            timeout_seconds=0.05,
            max_turns=3,
        )

        graph = StateGraph(IncidentState)
        graph.add_node("Triage", triage_node)
        for name, fn in worker_nodes.items():
            graph.add_node(name, fn)
            graph.add_edge(name, END)

        graph.add_edge(START, "Triage")
        graph.add_conditional_edges(
            "Triage",
            fan_out_workers,
            ["MetricsWorker", "LogsWorker", "TracesWorker", "InfraWorker"],
        )
        app = graph.compile()
        final_state = await app.ainvoke(_initial_state())

    # metrics 和 infra 正常完成，logs 报错、traces 超时均被隔离
    assert set(final_state["worker_sources_completed"]) == {"prometheus", "docker"}
    met_ids = [e.evidence_id for e in final_state["evidence"] if e.evidence_id.startswith("E-MET-")]
    assert met_ids == ["E-MET-01", "E-MET-02", "E-MET-03"]  # 严格止步于 3 轮
    assert any(err.startswith("logs:RuntimeError:") for err in final_state["worker_errors"])
    assert any(err.startswith("traces:TimeoutError:") for err in final_state["worker_errors"])
