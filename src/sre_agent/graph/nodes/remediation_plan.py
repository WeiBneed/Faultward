"""RemediationPlan 分流节点：根因白名单动作映射、10m 冷却期检查与 auto / manual_only 分流。"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from sre_agent.config import DEFAULT_ALLOWED_WRITE_TARGETS
from sre_agent.graph.state import IncidentState, RemediationPlanModel, RootCauseHypothesis

AutoActionType = Literal[
    "restart_container",
    "start_container",
    "rollback_service",
    "flush_redis_prefix",
]

# 根因标签 -> 受控白名单自愈动作映射（未列入者一律走 manual_only）
ROOT_CAUSE_ACTION_MAP: dict[str, dict[str, Any]] = {
    "deploy/bad_release_regression": {
        "action_type": "rollback_service",
        "risk_level": "medium",
        "is_compensatable": True,
        "build_params": lambda svc: {"name": svc, "target_version": "v1"},
        "build_rollback_params": lambda svc: {"name": svc, "target_version": "previous"},
        "dry_run_summary": lambda svc: f"将服务 {svc} 安全回滚至稳定版本 v1（保留原 Compose 网络与卷）",
    },
    "resource/oom_kill": {
        "action_type": "restart_container",
        "risk_level": "low",
        "is_compensatable": False,
        "build_params": lambda svc: {"name": svc},
        "build_rollback_params": lambda _svc: None,
        "dry_run_summary": lambda svc: f"重启因 OOM 异常退出的容器 {svc} 以恢复服务可用性",
    },
    "resource/process_hang": {
        "action_type": "restart_container",
        "risk_level": "low",
        "is_compensatable": False,
        "build_params": lambda svc: {"name": svc},
        "build_rollback_params": lambda _svc: None,
        "dry_run_summary": lambda svc: f"重启进程假死/线程池耗尽的容器 {svc}",
    },
    "resource/container_stopped": {
        "action_type": "start_container",
        "risk_level": "low",
        "is_compensatable": False,
        "build_params": lambda svc: {"name": svc},
        "build_rollback_params": lambda _svc: None,
        "dry_run_summary": lambda svc: f"拉起已停止的容器 {svc}",
    },
    "cache/redis_cache_pollution": {
        "action_type": "flush_redis_prefix",
        "risk_level": "low",
        "is_compensatable": False,
        "build_params": lambda svc: {"prefix": f"{svc}:cache:"},
        "build_rollback_params": lambda _svc: None,
        "dry_run_summary": lambda svc: f"清理受污染的 Redis 缓存前缀 {svc}:cache:",
    },
}

CooldownChecker = Callable[[str], Awaitable[datetime | None]]


def _build_manual_plan(
    top1: RootCauseHypothesis,
    *,
    reason: str,
) -> RemediationPlanModel:
    """构造 manual_only 人工处置预案与 Runbook。"""
    return RemediationPlanModel(
        action_id=f"act_{secrets.token_hex(4)}",
        action_type="manual_only",
        target_service=top1.service,
        params={},
        risk_level="high",
        is_compensatable=False,
        rollback_params=None,
        dry_run_summary=f"人工介入处置（{reason}）：目标服务 {top1.service}，根因 {top1.root_cause_id}",
        verification_checks=[
            f"确认 {top1.service} /health 探针连续返回 200",
            f"确认 {top1.service} 5xx 错误率回落至 < 1%",
        ],
        manual_runbook=[
            f"1. 原因说明：{reason}",
            f"2. 核对根因假设：{top1.root_cause_id}（置信度 {top1.confidence:.2f}），关联证据：{', '.join(top1.cited_evidence_ids)}",
            f"3. 登录目标环境排查 {top1.service} 配置、依赖数据库连接或网络策略后执行人工修复",
            "4. 修复完成后观察 Prometheus SLI 与错误日志 5 分钟确认恢复",
        ],
    )


def build_remediation_plan_node(
    *,
    allowed_write_targets: set[str] | frozenset[str] | None = None,
    cooldown_checker: CooldownChecker | None = None,
) -> Callable[[IncidentState], Awaitable[dict[str, Any]]]:
    """构造 RemediationPlan 异步分流节点。"""
    whitelist = set(
        allowed_write_targets
        if allowed_write_targets is not None
        else DEFAULT_ALLOWED_WRITE_TARGETS
    )

    async def remediation_plan_node(state: IncidentState) -> dict[str, Any]:
        hypotheses = state.get("hypotheses", [])
        if not hypotheses:
            return {"remediation_plan": None, "status": "insufficient_evidence"}

        top1 = hypotheses[0]
        target_service = top1.service
        spec = ROOT_CAUSE_ACTION_MAP.get(top1.root_cause_id)

        # 1. 非白名单根因动作 -> manual_required
        if spec is None:
            plan = _build_manual_plan(top1, reason="根因类型属于高危或需人工排查类，不在自动修复白名单内")
            return {"remediation_plan": plan, "status": "manual_required"}

        # 2. 目标服务不在受控写白名单内 -> manual_required
        if target_service not in whitelist:
            plan = _build_manual_plan(
                top1,
                reason=f"目标服务 '{target_service}' 不在 ALLOWED_WRITE_TARGETS 白名单内",
            )
            return {"remediation_plan": plan, "status": "manual_required"}

        # 3. 命中 10 分钟服务冷却锁 -> manual_required
        if cooldown_checker is not None:
            cooldown_until = await cooldown_checker(target_service)
            if cooldown_until is not None:
                plan = _build_manual_plan(
                    top1,
                    reason=f"目标服务 '{target_service}' 处于 10 分钟写操作冷却期内（截止 {cooldown_until.isoformat()}）",
                )
                return {"remediation_plan": plan, "status": "manual_required"}

        # 4. 命中白名单且未在冷却期 -> 生成受控自愈预案，进入 awaiting_approval
        plan = RemediationPlanModel(
            action_id=f"act_{secrets.token_hex(4)}",
            action_type=spec["action_type"],
            target_service=target_service,
            params=spec["build_params"](target_service),
            risk_level=spec["risk_level"],
            is_compensatable=spec["is_compensatable"],
            rollback_params=spec["build_rollback_params"](target_service),
            dry_run_summary=spec["dry_run_summary"](target_service),
            verification_checks=[
                f"GET /{target_service}/health 连续 3 次返回 200",
                f"{target_service} 5xx 错误率 < 1% 且 P95 延迟恢复正常",
            ],
            manual_runbook=[],
        )
        return {"remediation_plan": plan, "status": "awaiting_approval"}

    return remediation_plan_node


def route_after_remediation_plan(state: IncidentState) -> str:
    """RemediationPlan 出口路由：manual_required 直接结案，否则进入 HITL_Approval 挂起审批。"""
    status = state.get("status")
    if status == "manual_required":
        return "ManualRequired"
    if status == "insufficient_evidence":
        return "InsufficientEvidence"
    return "HITL_Approval"
