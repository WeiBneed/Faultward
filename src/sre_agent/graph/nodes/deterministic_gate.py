"""DeterministicGate 节点：证据充分性门控、单次缺失维度补采与预算校验。"""

from __future__ import annotations

from typing import Any

from langgraph.types import Send

from sre_agent.graph.nodes.triage import fan_out_workers
from sre_agent.graph.state import IncidentState
from sre_agent.mcp_client.registry import ReadOnlyWorkerRole

MIN_COMPLETED_SOURCES = 2
MAX_RETRY_COUNT = 1

# 数据源名 -> 对应只读 Worker 角色名
SOURCE_TO_ROLE: dict[str, ReadOnlyWorkerRole] = {
    "prometheus": "metrics",
    "loki": "logs",
    "tempo": "traces",
    "docker": "infra",
}


def find_missing_worker_roles(state: IncidentState) -> list[ReadOnlyWorkerRole]:
    """找出尚未成功返回证据的缺失 Worker 角色列表（用于单次定向补采）。"""
    completed = set(state.get("worker_sources_completed", []))
    missing: list[ReadOnlyWorkerRole] = []
    for source, role in SOURCE_TO_ROLE.items():
        if source not in completed:
            missing.append(role)
    return missing


async def deterministic_gate_node(state: IncidentState) -> dict[str, Any]:
    """确定性充分性门控：有效维度 >= 2 且证据数 >= 1 放行；否则最多触发 1 次缺失维度补采。"""
    completed_sources = set(state.get("worker_sources_completed", []))
    evidence_count = len(state.get("evidence", []))
    retry_count = int(state.get("retry_count", 0))

    if len(completed_sources) >= MIN_COMPLETED_SOURCES and evidence_count >= 1:
        return {"status": "verifying"}

    if retry_count < MAX_RETRY_COUNT and find_missing_worker_roles(state):
        return {
            "retry_count": retry_count + 1,
            "status": "investigating",
        }

    return {"status": "insufficient_evidence"}


def route_after_gate(state: IncidentState) -> str | list[Send]:
    """DeterministicGate 出口路由：放行 CausalVerify / 定向补采缺失 Worker / 诚实拒答。"""
    status = state.get("status")
    if status == "verifying":
        return "CausalVerify"
    if status == "investigating":
        missing_roles = find_missing_worker_roles(state)
        if missing_roles:
            return fan_out_workers(state, target_roles=missing_roles)
    return "InsufficientEvidence"
