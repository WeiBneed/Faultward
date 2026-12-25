"""Alertmanager Webhook 接入路由：2m 风暴聚合、firing 启动图与 resolved 幂等扣减。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from sre_agent.api.recovery import LifecycleCoordinator
from sre_agent.api.security import verify_webhook_bearer
from sre_agent.db.incidents_repo import IncidentRepository
from sre_agent.graph.state import IncidentState

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])


class AlertItem(BaseModel):
    """Alertmanager 单条告警模型。"""

    status: str = Field(default="firing")
    fingerprint: str = Field(..., min_length=1)
    startsAt: str = Field(default_factory=lambda: datetime.now(UTC).isoformat().replace("+00:00", "Z"))
    labels: dict[str, Any] = Field(default_factory=dict)
    annotations: dict[str, Any] = Field(default_factory=dict)


class AlertmanagerWebhookPayload(BaseModel):
    """Alertmanager 标准 Webhook 推送载荷。"""

    status: str = Field(default="firing")
    alerts: list[AlertItem] = Field(default_factory=list)


def _build_initial_state(incident_id: str, alert: AlertItem) -> IncidentState:
    service = str(alert.labels.get("service") or "unknown")
    return {
        "incident_id": incident_id,
        "alert_payload": {"alerts": [alert.model_dump(mode="json")]},
        "affected_services": [service] if service != "unknown" else [],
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


@router.post("/alertmanager", dependencies=[Depends(verify_webhook_bearer)])
async def receive_alertmanager_webhook(
    payload: AlertmanagerWebhookPayload,
    request: Request,
) -> dict[str, Any]:
    """接收 Alertmanager 推送，按 firing/resolved 分别执行风暴聚合或幂等扣减。"""
    repo: IncidentRepository = request.app.state.repo
    coordinator: LifecycleCoordinator = request.app.state.coordinator
    results: list[dict[str, Any]] = []

    for alert in payload.alerts:
        alert_status = alert.status.lower()
        if alert_status == "resolved":
            res = await repo.ingest_resolved_alert(
                fingerprint=alert.fingerprint,
                starts_at_iso=alert.startsAt,
            )
            results.append(res)
            continue

        service = str(alert.labels.get("service") or "unknown")
        severity = str(alert.labels.get("severity") or "warning")
        res = await repo.ingest_firing_alert(
            fingerprint=alert.fingerprint,
            starts_at_iso=alert.startsAt,
            service=service,
            severity=severity,
            alert_summary={
                "fingerprint": alert.fingerprint,
                "labels": alert.labels,
                "annotations": alert.annotations,
                "startsAt": alert.startsAt,
            },
        )
        if res["action"] == "created":
            initial_state = _build_initial_state(res["incident_id"], alert)
            coordinator.schedule_graph_run(res["incident_id"], initial_state)
        results.append(res)

    return {"accepted": len(results), "results": results}
