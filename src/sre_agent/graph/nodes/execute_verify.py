"""受控执行闭环节点：PreCheck -> ExecuteAction -> VerifyHealth -> Rollback。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from sre_agent.graph.state import IncidentState
from sre_agent.mcp_client.adapter import MCPToolAdapter

# 目标服务健康探针回调：输入服务名，返回 True 表示健康
HealthProbeFn = Callable[[str], Awaitable[bool]]
# 工单告警是否已全部恢复检查回调：输入 incident_id，返回 True 表示 active_firing_count == 0
AlertResolvedChecker = Callable[[str], Awaitable[bool]]


def build_pre_check_node(
    health_probe: HealthProbeFn,
    *,
    alert_resolved_checker: AlertResolvedChecker | None = None,
) -> Callable[[IncidentState], Awaitable[dict[str, Any]]]:
    """构造 PreCheck 节点：执行写操作前复核故障是否已在外部自行恢复。"""

    async def pre_check_node(state: IncidentState) -> dict[str, Any]:
        plan = state.get("remediation_plan")
        if plan is None:
            return {
                "pre_check_result": {"already_healthy": False, "error": "missing_plan"},
                "status": "escalated",
            }

        target_service = plan.target_service
        alerts_resolved = True
        if alert_resolved_checker is not None:
            alerts_resolved = await alert_resolved_checker(state["incident_id"])

        probe_1 = await health_probe(target_service)
        probe_2 = await health_probe(target_service) if probe_1 else False

        if alerts_resolved and probe_1 and probe_2:
            return {
                "pre_check_result": {
                    "already_healthy": True,
                    "alerts_resolved": alerts_resolved,
                    "probes": [probe_1, probe_2],
                },
                "status": "resolved_externally",
            }

        return {
            "pre_check_result": {
                "already_healthy": False,
                "alerts_resolved": alerts_resolved,
                "probes": [probe_1, probe_2],
            },
            "status": "executing",
        }

    return pre_check_node


def route_after_pre_check(state: IncidentState) -> str:
    """PreCheck 出口路由：已恢复走 ResolvedExternally，仍异常走 ExecuteAction。"""
    status = state.get("status")
    if status == "resolved_externally":
        return "ResolvedExternally"
    if status == "escalated":
        return "Escalated"
    return "ExecuteAction"


def build_execute_action_node(
    adapter: MCPToolAdapter,
) -> Callable[[IncidentState], Awaitable[dict[str, Any]]]:
    """构造 ExecuteAction 节点：确定性代码携带一次性 execute 票据调用 docker-ops-mcp-rw。"""

    async def execute_action_node(state: IncidentState) -> dict[str, Any]:
        plan = state.get("remediation_plan")
        decision = state.get("approval_decision") or {}
        ticket = decision.get("ticket")

        if plan is None or plan.action_type == "manual_only" or not isinstance(ticket, dict):
            return {
                "execution_result": {"ok": False, "error": "missing_plan_or_execute_ticket"},
                "status": "escalated",
            }

        arguments = {**plan.params, "ticket": ticket, "dry_run": False}
        try:
            response = await adapter.call_write_tool(plan.action_type, arguments)
            return {
                "execution_result": {"ok": True, "response": response},
                "status": "executing",
            }
        except Exception as exc:
            return {
                "execution_result": {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                "status": "escalated",
            }

    return execute_action_node


def route_after_execute(state: IncidentState) -> str:
    """ExecuteAction 出口路由：写工具成功进 VerifyHealth，异常直接 Escalated。"""
    exec_res = state.get("execution_result") or {}
    if exec_res.get("ok") is True and state.get("status") != "escalated":
        return "VerifyHealth"
    return "Escalated"


def build_verify_health_node(
    health_probe: HealthProbeFn,
    *,
    probe_count: int = 3,
    probe_interval_seconds: float = 20.0,
) -> Callable[[IncidentState], Awaitable[dict[str, Any]]]:
    """构造 VerifyHealth 节点：60s 内连续 3 次健康探针达标则 resolved，否则触发回滚或升级。"""

    async def verify_health_node(state: IncidentState) -> dict[str, Any]:
        plan = state.get("remediation_plan")
        if plan is None:
            return {
                "verification_result": {"passed": False, "probes": []},
                "status": "escalated",
            }

        probes: list[bool] = []
        for idx in range(probe_count):
            if idx > 0 and probe_interval_seconds > 0:
                await asyncio.sleep(probe_interval_seconds)
            ok = await health_probe(plan.target_service)
            probes.append(ok)
            if not ok:
                break

        passed = len(probes) == probe_count and all(probes)
        if passed:
            return {
                "verification_result": {"passed": True, "probes": probes},
                "status": "resolved",
            }

        return {
            "verification_result": {"passed": False, "probes": probes},
            "status": "executing",
        }

    return verify_health_node


def route_after_verify_health(state: IncidentState) -> str:
    """VerifyHealth 出口路由：通过 -> Resolved；失败且可补偿 -> Rollback；不可补偿 -> Escalated。"""
    if state.get("status") == "resolved":
        return "Resolved"
    plan = state.get("remediation_plan")
    if plan is not None and plan.is_compensatable:
        return "Rollback"
    return "Escalated"


def build_rollback_node(
    adapter: MCPToolAdapter,
) -> Callable[[IncidentState], Awaitable[dict[str, Any]]]:
    """构造 Rollback 节点：使用专用 compensate 票据与 rollback_params 执行补偿回滚。"""

    async def rollback_node(state: IncidentState) -> dict[str, Any]:
        plan = state.get("remediation_plan")
        decision = state.get("approval_decision") or {}
        compensate_ticket = decision.get("compensate_ticket")

        if (
            plan is None
            or not plan.is_compensatable
            or not isinstance(plan.rollback_params, dict)
            or not isinstance(compensate_ticket, dict)
        ):
            return {
                "rollback_result": {"ok": False, "error": "missing_compensate_ticket_or_params"},
                "status": "escalated",
            }

        arguments = {**plan.rollback_params, "ticket": compensate_ticket, "dry_run": False}
        try:
            response = await adapter.call_write_tool(plan.action_type, arguments)
            return {
                "rollback_result": {"ok": True, "response": response},
                "status": "rolled_back",
            }
        except Exception as exc:
            return {
                "rollback_result": {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                "status": "escalated",
            }

    return rollback_node


def route_after_rollback(state: IncidentState) -> str:
    """Rollback 出口路由：补偿成功 -> RolledBack，失败 -> Escalated。"""
    if state.get("status") == "rolled_back":
        return "RolledBack"
    return "Escalated"
