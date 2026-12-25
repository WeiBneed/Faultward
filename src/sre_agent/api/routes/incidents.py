"""工单查询与人工审批 REST API 路由（/approve 同步 CAS 抢锁返 202，/reject 对称收敛）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from sre_agent.api.recovery import LifecycleCoordinator
from sre_agent.api.security import verify_api_key
from sre_agent.db.incidents_repo import (
    CooldownActiveError,
    IncidentRepository,
    InvalidIncidentStateError,
)

router = APIRouter(
    prefix="/api/v1/incidents",
    tags=["incidents"],
    dependencies=[Depends(verify_api_key)],
)


class ApprovalRequest(BaseModel):
    """人工审批请求体（批准或拒绝）。"""

    approver: str = Field(..., min_length=1, max_length=64)
    comment: str = Field(default="", max_length=500)


@router.get("")
async def list_incidents(
    request: Request,
    status_filter: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """按创建时间倒序查询故障工单列表。"""
    repo: IncidentRepository = request.app.state.repo
    items = await repo.list_incidents(status=status_filter, limit=min(max(limit, 1), 200))
    return {"items": items, "count": len(items)}


@router.get("/{incident_id}")
async def get_incident_detail(incident_id: str, request: Request) -> dict[str, Any]:
    """查询单张工单完整详情及全链路审计日志。"""
    repo: IncidentRepository = request.app.state.repo
    incident = await repo.get_incident(incident_id)
    if incident is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "ERR_NOT_FOUND", "message": f"Incident '{incident_id}' not found"},
        )
    audit_logs = await repo.get_audit_logs(incident_id)
    return {**incident, "audit_logs": audit_logs}


@router.post("/{incident_id}/approve", status_code=status.HTTP_202_ACCEPTED)
async def approve_incident(
    incident_id: str,
    body: ApprovalRequest,
    request: Request,
) -> dict[str, Any]:
    """审批通过：先同步执行冷却检查 + CAS 抢锁 + 票据落库，再返回 202 并异步唤醒图执行。"""
    repo: IncidentRepository = request.app.state.repo
    coordinator: LifecycleCoordinator = request.app.state.coordinator
    ticket_secret: str = request.app.state.ticket_secret

    incident = await repo.get_incident(incident_id)
    if incident is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "ERR_NOT_FOUND", "message": f"Incident '{incident_id}' not found"},
        )

    plan = incident.get("remediation_plan")
    if not isinstance(plan, dict) or plan.get("action_type") == "manual_only":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "ERR_INVALID_STATE",
                "message": "Incident has no executable auto-remediation plan",
            },
        )

    try:
        exec_ticket, comp_ticket = await repo.approve_incident_atomic(
            incident_id=incident_id,
            approver=body.approver,
            ticket_secret=ticket_secret,
            action_type=plan["action_type"],
            target_service=plan["target_service"],
            params=plan.get("params", {}),
            is_compensatable=bool(plan.get("is_compensatable", False)),
            compensate_params=plan.get("rollback_params"),
            comment=body.comment,
        )
    except CooldownActiveError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"error": "ERR_COOLDOWN_ACTIVE", "message": str(exc)},
        ) from exc
    except InvalidIncidentStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "ERR_INVALID_STATE", "message": str(exc)},
        ) from exc

    resume_payload: dict[str, Any] = {
        "approved": True,
        "approver": body.approver,
        "comment": body.comment,
        "ticket": exec_ticket.model_dump(mode="json"),
        "compensate_ticket": comp_ticket.model_dump(mode="json") if comp_ticket else None,
    }
    coordinator.schedule_graph_resume(incident_id, resume_payload)

    return {
        "incident_id": incident_id,
        "status": "executing",
        "ticket_id": exec_ticket.ticket_id,
        "compensate_ticket_id": comp_ticket.ticket_id if comp_ticket else None,
    }


@router.post("/{incident_id}/reject")
async def reject_incident(
    incident_id: str,
    body: ApprovalRequest,
    request: Request,
) -> dict[str, Any]:
    """审批拒绝：同步原子 CAS 置为 rejected，并异步唤醒图收敛 Checkpoint。"""
    repo: IncidentRepository = request.app.state.repo
    coordinator: LifecycleCoordinator = request.app.state.coordinator

    try:
        await repo.reject_incident_atomic(
            incident_id=incident_id,
            approver=body.approver,
            comment=body.comment,
        )
    except InvalidIncidentStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "ERR_INVALID_STATE", "message": str(exc)},
        ) from exc

    coordinator.schedule_graph_resume(
        incident_id,
        {"approved": False, "approver": body.approver, "comment": body.comment},
    )
    return {"incident_id": incident_id, "status": "rejected"}
