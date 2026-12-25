"""Triage 分诊节点：锚定故障窗/基线窗，并通过 LangGraph Send API 并行扇出 4 路只读 Worker。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from langgraph.types import Send

from sre_agent.graph.state import IncidentState
from sre_agent.mcp_client.registry import ReadOnlyWorkerRole

# 4 个只读 Worker 在 LangGraph 中的标准节点名映射
ROLE_TO_NODE_NAME: dict[ReadOnlyWorkerRole, str] = {
    "metrics": "MetricsWorker",
    "logs": "LogsWorker",
    "traces": "TracesWorker",
    "infra": "InfraWorker",
}

DEFAULT_LAB_SERVICES: tuple[str, ...] = (
    "api-gateway",
    "order-service",
    "payment-service",
)


def _to_iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_alert_anchor_time(alert_payload: dict[str, Any]) -> datetime:
    """从告警载荷中提取最早的 startsAt 作为时间窗锚点 t0（缺失时回退当前 UTC 时间）。"""
    candidates: list[datetime] = []

    raw_starts = alert_payload.get("startsAt") or alert_payload.get("earliest_alert_starts_at")
    if isinstance(raw_starts, str) and raw_starts.strip():
        candidates.append(datetime.fromisoformat(raw_starts.replace("Z", "+00:00")).astimezone(UTC))

    alerts = alert_payload.get("alerts")
    if isinstance(alerts, list):
        for item in alerts:
            if isinstance(item, dict):
                ts = item.get("startsAt")
                if isinstance(ts, str) and ts.strip():
                    candidates.append(
                        datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)
                    )

    return min(candidates) if candidates else datetime.now(UTC)


def extract_affected_services(
    alert_payload: dict[str, Any],
    existing_services: list[str] | None = None,
) -> list[str]:
    """从告警载荷与已有列表中提取去重后的受影响微服务列表。"""
    services: list[str] = list(existing_services or [])

    labels = alert_payload.get("labels")
    if isinstance(labels, dict) and isinstance(labels.get("service"), str):
        services.append(labels["service"].strip())

    alerts = alert_payload.get("alerts")
    if isinstance(alerts, list):
        for item in alerts:
            if isinstance(item, dict):
                item_labels = item.get("labels")
                if isinstance(item_labels, dict) and isinstance(item_labels.get("service"), str):
                    services.append(item_labels["service"].strip())

    cleaned = list(dict.fromkeys(s for s in services if s))
    return cleaned if cleaned else list(DEFAULT_LAB_SERVICES)


def compute_time_windows(t0: datetime) -> tuple[tuple[str, str], tuple[str, str]]:
    """根据锚点时间 t0 计算标准故障窗 [t0-5m, t0+2m] 与基线窗 [t0-20m, t0-5m]。"""
    inc_start = t0 - timedelta(minutes=5)
    inc_end = t0 + timedelta(minutes=2)
    base_start = t0 - timedelta(minutes=20)
    base_end = t0 - timedelta(minutes=5)
    return (_to_iso_z(inc_start), _to_iso_z(inc_end)), (_to_iso_z(base_start), _to_iso_z(base_end))


async def triage_node(state: IncidentState) -> dict[str, Any]:
    """Triage 分诊节点：零 LLM 消耗，确定性锚定时间窗与受影响服务并推进至 investigating。"""
    alert_payload = state.get("alert_payload") or {}
    t0 = parse_alert_anchor_time(alert_payload)
    incident_window, baseline_window = compute_time_windows(t0)
    affected_services = extract_affected_services(
        alert_payload,
        state.get("affected_services"),
    )
    return {
        "affected_services": affected_services,
        "incident_window": incident_window,
        "baseline_window": baseline_window,
        "status": "investigating",
    }


def fan_out_workers(
    state: IncidentState,
    *,
    target_roles: list[ReadOnlyWorkerRole] | None = None,
) -> list[Send]:
    """通过 LangGraph Send API 并行扇出只读 Worker，每个 Worker 仅接收最小隔离上下文。"""
    roles: list[ReadOnlyWorkerRole] = (
        target_roles if target_roles is not None else ["metrics", "logs", "traces", "infra"]
    )
    sends: list[Send] = []
    for role in roles:
        node_name = ROLE_TO_NODE_NAME[role]
        worker_input = {
            "incident_id": state["incident_id"],
            "worker_role": role,
            "affected_services": list(state.get("affected_services", [])),
            "incident_window": state["incident_window"],
            "baseline_window": state["baseline_window"],
        }
        sends.append(Send(node_name, worker_input))
    return sends
