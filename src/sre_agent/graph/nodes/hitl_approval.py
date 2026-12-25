"""HITL_Approval 人工审批挂起节点：严格遵守 interrupt() 前零非幂等副作用铁律。"""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from sre_agent.graph.state import IncidentState


async def hitl_approval_node(state: IncidentState) -> dict[str, Any]:
    """人工审批挂起节点。

    注意：LangGraph 在 Command(resume=...) 恢复时会从头重跑本节点直至 interrupt()，
    因此 interrupt() 之前严禁放置任何写数据库、签发票据或外部通知等非幂等副作用。
    """
    plan = state.get("remediation_plan")
    hypotheses = state.get("hypotheses", [])
    top1 = hypotheses[0].model_dump(mode="json") if hypotheses else None

    interrupt_payload = {
        "incident_id": state["incident_id"],
        "affected_services": state.get("affected_services", []),
        "top_hypothesis": top1,
        "remediation_plan": plan.model_dump(mode="json") if plan is not None else None,
    }

    # 在此处持久化挂起，等待外部通过 Command(resume=decision) 注入审批结果与票据
    decision = interrupt(interrupt_payload)

    if isinstance(decision, dict) and decision.get("approved") is True:
        return {
            "approval_decision": decision,
            "status": "executing",
        }

    return {
        "approval_decision": decision if isinstance(decision, dict) else {"approved": False},
        "status": "rejected",
    }


def route_after_hitl(state: IncidentState) -> str:
    """HITL_Approval 出口路由：批准走 PreCheck，拒绝走 Rejected 终态收敛。"""
    if state.get("status") == "executing":
        return "PreCheck"
    return "Rejected"
