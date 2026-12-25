"""Faultward 核心状态机数据模型（Pydantic v2 + TypedDict）与幂等去重 Reducer。"""

from __future__ import annotations

from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

# 12 个标准工单生命周期状态枚举（与 agent-db CHECK 约束 100% 对齐）
IncidentStatus = Literal[
    "triaging",
    "investigating",
    "verifying",
    "awaiting_approval",
    "executing",
    "resolved",
    "resolved_externally",
    "manual_required",
    "rolled_back",
    "rejected",
    "insufficient_evidence",
    "escalated",
]

# 终态集合（不可再自动推进）
TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        "resolved",
        "resolved_externally",
        "manual_required",
        "rolled_back",
        "rejected",
        "insufficient_evidence",
        "escalated",
    }
)

# 启动崩溃恢复允许自动续跑的纯只读阶段集合
RECOVERABLE_READONLY_STATUSES: frozenset[str] = frozenset(
    {
        "triaging",
        "investigating",
        "verifying",
    }
)

# 告警严重等级优先级（数值越大越严重）
SEVERITY_RANK: dict[str, int] = {
    "info": 1,
    "warning": 2,
    "critical": 3,
}


class EvidenceItem(BaseModel):
    """单条结构化诊断证据卡片（由只读 Worker 确定性分配 evidence_id）。"""

    evidence_id: str = Field(
        ...,
        min_length=1,
        description="确定性证据编号，如 E-MET-01 / E-LOG-01 / E-TRC-01 / E-DOC-01",
    )
    source: Literal["prometheus", "loki", "tempo", "docker"]
    service: str = Field(..., min_length=1)
    time_range: tuple[str, str]  # (start_iso8601, end_iso8601)
    first_breach_ts: str | None = None  # 首次越界时间戳(ISO8601)，用于因果时序评分
    summary: str = Field(..., max_length=400)  # 确定性预过滤后的结构化事实摘要
    raw_ref: str = Field(..., min_length=1)  # 工具名与规范化参数引用，供审计回放
    anomaly_score: float = Field(default=0.0, ge=0.0, le=1.0)
    structured_data: dict[str, Any] = Field(default_factory=dict)


class RootCauseHypothesis(BaseModel):
    """CausalVerify 产出的单条根因假设（Top-1 至 Top-3）。"""

    rank: int = Field(..., ge=1, le=3)
    root_cause_id: str = Field(..., min_length=1)  # 标准标签，如 deploy/bad_release_regression
    service: str = Field(..., min_length=1)
    category: Literal["resource", "db", "config", "deploy", "network", "cache", "unknown"]
    description: str = Field(..., min_length=1)
    confidence: float = Field(..., ge=0.0, le=1.0)
    cited_evidence_ids: list[str] = Field(default_factory=list)  # 后置校验器强制保证 100% 真实存在
    causal_chain: list[str] = Field(default_factory=list)


class RemediationPlanModel(BaseModel):
    """RemediationPlan 节点生成的受控修复预案或人工 Runbook。"""

    action_id: str = Field(..., min_length=1)
    action_type: Literal[
        "restart_container",
        "start_container",
        "rollback_service",
        "flush_redis_prefix",
        "manual_only",
    ]
    target_service: str = Field(..., min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)
    risk_level: Literal["low", "medium", "high"]
    is_compensatable: bool  # True 仅当存在确定性逆操作（如 rollback_service）
    rollback_params: dict[str, Any] | None = None
    dry_run_summary: str = Field(..., min_length=1)
    verification_checks: list[str] = Field(default_factory=list)
    manual_runbook: list[str] = Field(default_factory=list)


def _coerce_evidence_item(item: EvidenceItem | dict[str, Any]) -> EvidenceItem:
    """兼容 LangGraph Checkpoint 反序列化后的 dict 与 Pydantic 模型实例。"""
    if isinstance(item, EvidenceItem):
        return item
    return EvidenceItem.model_validate(item)


def merge_evidence_dedup(
    existing: list[EvidenceItem],
    incoming: list[EvidenceItem],
) -> list[EvidenceItem]:
    """按 evidence_id 幂等去重合并，防止单次补采或节点重入产生重复证据卡片。"""
    merged: dict[str, EvidenceItem] = {}
    for raw in existing:
        item = _coerce_evidence_item(raw)
        merged[item.evidence_id] = item
    for raw in incoming:
        item = _coerce_evidence_item(raw)
        merged[item.evidence_id] = item
    return list(merged.values())


def merge_errors_dedup(existing: list[str], incoming: list[str]) -> list[str]:
    """按首次出现顺序幂等去重合并字符串列表（用于已完成数据源与错误信息）。"""
    return list(dict.fromkeys([*existing, *incoming]))


class IncidentState(TypedDict):
    """LangGraph 主图全局状态定义。"""

    incident_id: str
    alert_payload: dict[str, Any]
    affected_services: list[str]
    incident_window: tuple[str, str]  # [t0 - 5m, t0 + 2m]
    baseline_window: tuple[str, str]  # [t0 - 20m, t0 - 5m]
    evidence: Annotated[list[EvidenceItem], merge_evidence_dedup]
    worker_sources_completed: Annotated[list[str], merge_errors_dedup]
    worker_errors: Annotated[list[str], merge_errors_dedup]
    retry_count: int
    hypotheses: list[RootCauseHypothesis]
    remediation_plan: RemediationPlanModel | None
    approval_decision: dict[str, Any] | None  # {"approved": bool, "approver": str, "ticket": ..., "comment": str}
    pre_check_result: dict[str, Any] | None
    execution_result: dict[str, Any] | None
    verification_result: dict[str, Any] | None
    rollback_result: dict[str, Any] | None
    status: IncidentStatus
