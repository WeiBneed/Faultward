"""Faultward LangGraph 主图装配器与 AsyncPostgresSaver Checkpointer 初始化。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from psycopg_pool import AsyncConnectionPool

from sre_agent.graph.nodes.causal_verify import (
    CausalReasoner,
    build_causal_verify_node,
    route_after_causal_verify,
)
from sre_agent.graph.nodes.deterministic_gate import (
    deterministic_gate_node,
    route_after_gate,
)
from sre_agent.graph.nodes.execute_verify import (
    AlertResolvedChecker,
    HealthProbeFn,
    build_execute_action_node,
    build_pre_check_node,
    build_rollback_node,
    build_verify_health_node,
    route_after_execute,
    route_after_pre_check,
    route_after_rollback,
    route_after_verify_health,
)
from sre_agent.graph.nodes.hitl_approval import hitl_approval_node, route_after_hitl
from sre_agent.graph.nodes.remediation_plan import (
    CooldownChecker,
    build_remediation_plan_node,
    route_after_remediation_plan,
)
from sre_agent.graph.nodes.triage import fan_out_workers, triage_node
from sre_agent.graph.nodes.workers import WorkerToolPlanner, build_worker_nodes
from sre_agent.graph.state import IncidentState, IncidentStatus
from sre_agent.mcp_client.adapter import MCPToolAdapter

StateSyncHook = Callable[[IncidentState, str], Awaitable[None]]


async def create_postgres_checkpointer(pool: AsyncConnectionPool) -> AsyncPostgresSaver:
    """基于独立 agent-db 异步连接池初始化 LangGraph AsyncPostgresSaver 并建表。"""
    checkpointer = AsyncPostgresSaver(pool)
    await checkpointer.setup()
    return checkpointer


def _make_terminal_node(
    terminal_status: IncidentStatus,
    node_name: str,
    on_terminal: StateSyncHook | None = None,
) -> Callable[[IncidentState], Awaitable[dict[str, Any]]]:
    """构造标准终态收口节点，可选触发双状态同步落库。"""

    async def _terminal(state: IncidentState) -> dict[str, Any]:
        updated = {**state, "status": terminal_status}
        if on_terminal is not None:
            await on_terminal(updated, node_name)  # type: ignore[arg-type]
        return {"status": terminal_status}

    _terminal.__name__ = f"terminal_{terminal_status}_node"
    return _terminal


def build_incident_graph(
    *,
    adapter: MCPToolAdapter,
    reasoner: CausalReasoner,
    health_probe: HealthProbeFn,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    worker_planner: WorkerToolPlanner | None = None,
    cooldown_checker: CooldownChecker | None = None,
    alert_resolved_checker: AlertResolvedChecker | None = None,
    allowed_write_targets: set[str] | frozenset[str] | None = None,
    worker_timeout_seconds: float = 20.0,
    worker_max_turns: int = 3,
    verify_probe_count: int = 3,
    verify_probe_interval_seconds: float = 20.0,
    on_terminal: StateSyncHook | None = None,
) -> Any:
    """装配完整的 Faultward LangGraph 状态机并编译返回可执行图实例。"""
    graph = StateGraph(IncidentState)

    # 1. 注册诊断与分流节点
    graph.add_node("Triage", triage_node)
    worker_nodes = build_worker_nodes(
        adapter,
        planner=worker_planner,
        timeout_seconds=worker_timeout_seconds,
        max_turns=worker_max_turns,
    )
    for name, fn in worker_nodes.items():
        graph.add_node(name, fn)
        graph.add_edge(name, "DeterministicGate")

    graph.add_node("DeterministicGate", deterministic_gate_node)
    graph.add_node("CausalVerify", build_causal_verify_node(reasoner))
    graph.add_node(
        "RemediationPlan",
        build_remediation_plan_node(
            allowed_write_targets=allowed_write_targets,
            cooldown_checker=cooldown_checker,
        ),
    )

    # 2. 注册人工审批与受控执行闭环节点
    graph.add_node("HITL_Approval", hitl_approval_node)
    graph.add_node(
        "PreCheck",
        build_pre_check_node(health_probe, alert_resolved_checker=alert_resolved_checker),
    )
    graph.add_node("ExecuteAction", build_execute_action_node(adapter))
    graph.add_node(
        "VerifyHealth",
        build_verify_health_node(
            health_probe,
            probe_count=verify_probe_count,
            probe_interval_seconds=verify_probe_interval_seconds,
        ),
    )
    graph.add_node("Rollback", build_rollback_node(adapter))

    # 3. 注册 7 个标准终态收口节点
    terminal_map: dict[str, IncidentStatus] = {
        "InsufficientEvidence": "insufficient_evidence",
        "ManualRequired": "manual_required",
        "Rejected": "rejected",
        "ResolvedExternally": "resolved_externally",
        "Resolved": "resolved",
        "RolledBack": "rolled_back",
        "Escalated": "escalated",
    }
    for t_name, t_status in terminal_map.items():
        graph.add_node(t_name, _make_terminal_node(t_status, t_name, on_terminal))
        graph.add_edge(t_name, END)

    # 4. 连接完整状态流转边
    graph.add_edge(START, "Triage")
    graph.add_conditional_edges(
        "Triage",
        fan_out_workers,
        ["MetricsWorker", "LogsWorker", "TracesWorker", "InfraWorker"],
    )
    graph.add_conditional_edges(
        "DeterministicGate",
        route_after_gate,
        [
            "CausalVerify",
            "InsufficientEvidence",
            "MetricsWorker",
            "LogsWorker",
            "TracesWorker",
            "InfraWorker",
        ],
    )
    graph.add_conditional_edges(
        "CausalVerify",
        route_after_causal_verify,
        {"RemediationPlan": "RemediationPlan", "InsufficientEvidence": "InsufficientEvidence"},
    )
    graph.add_conditional_edges(
        "RemediationPlan",
        route_after_remediation_plan,
        {
            "HITL_Approval": "HITL_Approval",
            "ManualRequired": "ManualRequired",
            "InsufficientEvidence": "InsufficientEvidence",
        },
    )
    graph.add_conditional_edges(
        "HITL_Approval",
        route_after_hitl,
        {"PreCheck": "PreCheck", "Rejected": "Rejected"},
    )
    graph.add_conditional_edges(
        "PreCheck",
        route_after_pre_check,
        {
            "ExecuteAction": "ExecuteAction",
            "ResolvedExternally": "ResolvedExternally",
            "Escalated": "Escalated",
        },
    )
    graph.add_conditional_edges(
        "ExecuteAction",
        route_after_execute,
        {"VerifyHealth": "VerifyHealth", "Escalated": "Escalated"},
    )
    graph.add_conditional_edges(
        "VerifyHealth",
        route_after_verify_health,
        {"Resolved": "Resolved", "Rollback": "Rollback", "Escalated": "Escalated"},
    )
    graph.add_conditional_edges(
        "Rollback",
        route_after_rollback,
        {"RolledBack": "RolledBack", "Escalated": "Escalated"},
    )

    return graph.compile(checkpointer=checkpointer)
