"""T3.1 验收测试：核心 State 模型、幂等去重 Reducer、Token 预算器与 IncidentRepository。"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from sre_agent.db.incidents_repo import (
    CooldownActiveError,
    IncidentRepository,
    InvalidIncidentStateError,
)
from sre_agent.db.pool import open_async_pool
from sre_agent.graph.budget import (
    MAX_TOTAL_EVIDENCE_TOKENS,
    estimate_evidence_tokens,
    truncate_evidence_to_budget,
)
from sre_agent.graph.state import (
    EvidenceItem,
    IncidentState,
    IncidentStatus,
    RemediationPlanModel,
    RootCauseHypothesis,
    merge_errors_dedup,
    merge_evidence_dedup,
)

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def _make_evidence(
    evidence_id: str,
    *,
    source: str = "prometheus",
    service: str = "order-service",
    anomaly_score: float = 0.8,
    first_breach_ts: str | None = "2026-12-25T10:00:00Z",
    summary: str = "CPU usage spiked above 90%",
    payload_padding: str = "",
) -> EvidenceItem:
    return EvidenceItem(
        evidence_id=evidence_id,
        source=source,  # type: ignore[arg-type]
        service=service,
        time_range=("2026-12-25T09:55:00Z", "2026-12-25T10:02:00Z"),
        first_breach_ts=first_breach_ts,
        summary=summary,
        raw_ref=f"{source}.query(service={service})",
        anomaly_score=anomaly_score,
        structured_data={"detail": payload_padding} if payload_padding else {},
    )


def test_status_enum_and_merge_reducers() -> None:
    """验证 12 状态枚举完整性以及 evidence / errors 幂等去重合并。"""
    statuses = set(get_args(IncidentStatus))
    assert len(statuses) == 12
    assert {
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
    } == statuses

    e1 = _make_evidence("E-MET-01", summary="old summary")
    e1_updated = _make_evidence("E-MET-01", summary="updated summary")
    e2 = _make_evidence("E-LOG-01", source="loki", summary="timeout error")

    merged = merge_evidence_dedup([e1], [e1_updated, e2])
    assert len(merged) == 2
    by_id = {item.evidence_id: item for item in merged}
    assert by_id["E-MET-01"].summary == "updated summary"
    assert "E-LOG-01" in by_id

    errors = merge_errors_dedup(["loki_timeout", "tempo_empty"], ["loki_timeout", "docker_err"])
    assert errors == ["loki_timeout", "tempo_empty", "docker_err"]


def test_budget_truncation_orders_by_score_and_breach_ts() -> None:
    """验证 cl100k_base 预算截断器严格控制 <= 4,500 tokens 且优先保留高分早发证据。"""
    big_pad = "error_stack_frame_token " * 180
    items = [
        _make_evidence(
            f"E-LOW-{i:02d}",
            anomaly_score=0.3,
            first_breach_ts="2026-12-25T10:01:00Z",
            payload_padding=big_pad,
        )
        for i in range(15)
    ]
    # 插入两条高分证据，其中 E-HIGH-EARLY 的首次越界时间更早
    high_late = _make_evidence(
        "E-HIGH-LATE",
        anomaly_score=0.95,
        first_breach_ts="2026-12-25T10:00:30Z",
        payload_padding=big_pad,
    )
    high_early = _make_evidence(
        "E-HIGH-EARLY",
        anomaly_score=0.95,
        first_breach_ts="2026-12-25T10:00:05Z",
        payload_padding=big_pad,
    )
    items.extend([high_late, high_early])

    retained, total_tokens, dropped = truncate_evidence_to_budget(
        items, max_tokens=MAX_TOTAL_EVIDENCE_TOKENS
    )
    assert total_tokens <= MAX_TOTAL_EVIDENCE_TOKENS
    assert dropped > 0
    assert retained[0].evidence_id == "E-HIGH-EARLY"
    assert retained[1].evidence_id == "E-HIGH-LATE"
    assert sum(estimate_evidence_tokens(x) for x in retained) == total_tokens


@pytest.mark.asyncio
async def test_incident_repo_storm_merge_resolved_and_atomic_cas() -> None:
    """针对真实 agent-db 验证 2m 风暴聚合、resolved 幂等扣减、原子 CAS 审批与超期回收。"""
    created_ids: list[str] = []
    test_service = "order-service-test-t31"
    ticket_secret = "unit-test-hmac-secret-t31"

    async with open_async_pool() as pool:
        repo = IncidentRepository(pool)
        try:
            # 1. 首条 firing 告警 -> created
            r1 = await repo.ingest_firing_alert(
                fingerprint="fp_t31_001",
                starts_at_iso="2026-12-25T10:00:00Z",
                service=test_service,
                severity="warning",
                alert_summary={"alertname": "HighLatency"},
            )
            assert r1["action"] == "created"
            inc_id = r1["incident_id"]
            created_ids.append(inc_id)

            # 2. 相同 dedup_key 重推 -> deduplicated
            r_dup = await repo.ingest_firing_alert(
                fingerprint="fp_t31_001",
                starts_at_iso="2026-12-25T10:00:00Z",
                service=test_service,
                severity="warning",
                alert_summary={"alertname": "HighLatency"},
            )
            assert r_dup["action"] == "deduplicated"
            assert r_dup["incident_id"] == inc_id

            # 3. 2 分钟内第二条不同告警 -> merged，严重等级升级为 critical，active_firing_count=2
            r2 = await repo.ingest_firing_alert(
                fingerprint="fp_t31_002",
                starts_at_iso="2026-12-25T09:59:50Z",
                service="api-gateway",
                severity="critical",
                alert_summary={"alertname": "High5xx"},
            )
            assert r2["action"] == "merged"
            assert r2["incident_id"] == inc_id

            inc = await repo.get_incident(inc_id)
            assert inc is not None
            assert inc["severity"] == "critical"
            assert inc["active_firing_count"] == 2
            assert set(inc["affected_services"]) == {test_service, "api-gateway"}

            # 4. resolved 恢复事件幂等扣减（同一条推两次只扣一次）
            res1 = await repo.ingest_resolved_alert(
                fingerprint="fp_t31_001", starts_at_iso="2026-12-25T10:00:00Z"
            )
            assert res1["action"] == "resolved_decremented"
            assert res1["active_firing_count"] == 1

            res1_again = await repo.ingest_resolved_alert(
                fingerprint="fp_t31_001", starts_at_iso="2026-12-25T10:00:00Z"
            )
            assert res1_again["action"] == "ignored"

            res2 = await repo.ingest_resolved_alert(
                fingerprint="fp_t31_002", starts_at_iso="2026-12-25T09:59:50Z"
            )
            assert res2["active_firing_count"] == 0
            inc_after_res = await repo.get_incident(inc_id)
            assert inc_after_res is not None
            assert inc_after_res["alerts_resolved_at"] is not None

            # 5. 双状态同步：推进至 awaiting_approval
            state: IncidentState = {
                "incident_id": inc_id,
                "alert_payload": {},
                "affected_services": [test_service],
                "incident_window": ("2026-12-25T09:55:00Z", "2026-12-25T10:02:00Z"),
                "baseline_window": ("2026-12-25T09:40:00Z", "2026-12-25T09:55:00Z"),
                "evidence": [_make_evidence("E-MET-01", service=test_service)],
                "worker_sources_completed": ["prometheus", "loki"],
                "worker_errors": [],
                "retry_count": 0,
                "hypotheses": [
                    RootCauseHypothesis(
                        rank=1,
                        root_cause_id="deploy/bad_release_regression",
                        service=test_service,
                        category="deploy",
                        description="Bad release caused 5xx spike",
                        confidence=0.91,
                        cited_evidence_ids=["E-MET-01"],
                        causal_chain=["release v2 -> 5xx"],
                    )
                ],
                "remediation_plan": RemediationPlanModel(
                    action_id="act_01",
                    action_type="rollback_service",
                    target_service=test_service,
                    params={"name": test_service, "target_version": "v1"},
                    risk_level="medium",
                    is_compensatable=True,
                    rollback_params={"name": test_service, "target_version": "previous"},
                    dry_run_summary="Rollback to v1",
                    verification_checks=["GET /health == 200"],
                ),
                "approval_decision": None,
                "pre_check_result": None,
                "execution_result": None,
                "verification_result": None,
                "rollback_result": None,
                "status": "awaiting_approval",
            }
            await repo.sync_from_state(
                state,
                node_name="RemediationPlan",
                event_type="verify",
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
                total_tokens_delta=1200,
                cost_usd_delta=0.0025,
            )

            # 6. 同步原子 CAS 审批通过（同时签发 execute + compensate 双票据）
            exec_tkt, comp_tkt = await repo.approve_incident_atomic(
                incident_id=inc_id,
                approver="sre_admin",
                ticket_secret=ticket_secret,
                action_type="rollback_service",
                target_service=test_service,
                params={"name": test_service, "target_version": "v1"},
                is_compensatable=True,
                compensate_params={"name": test_service, "target_version": "previous"},
            )
            assert exec_tkt.ticket_purpose == "execute"
            assert comp_tkt is not None
            assert comp_tkt.ticket_purpose == "compensate"

            # 7. 重复审批（并发双击）必须被原子 CAS 拦截
            with pytest.raises(InvalidIncidentStateError):
                await repo.approve_incident_atomic(
                    incident_id=inc_id,
                    approver="sre_admin",
                    ticket_secret=ticket_secret,
                    action_type="rollback_service",
                    target_service=test_service,
                    params={"name": test_service, "target_version": "v1"},
                )

            # 8. 插入冷却锁，验证新工单审批时被 CooldownActiveError 拦截
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO service_cooldowns (
                        target_service, last_incident_id, last_action_type,
                        last_action_at, cooldown_until
                    ) VALUES (%s, %s, 'rollback_service', NOW(), NOW() + INTERVAL '10 minutes')
                    """,
                    (test_service, inc_id),
                )
                await conn.commit()

            r3 = await repo.ingest_firing_alert(
                fingerprint="fp_t31_003",
                starts_at_iso="2026-12-25T10:05:00Z",
                service=test_service,
                severity="warning",
                alert_summary={"alertname": "SecondAlert"},
            )
            assert r3["action"] == "created"
            inc_id_2 = r3["incident_id"]
            created_ids.append(inc_id_2)

            state_2 = dict(state)
            state_2["incident_id"] = inc_id_2
            state_2["status"] = "awaiting_approval"
            await repo.sync_from_state(
                state_2,  # type: ignore[arg-type]
                node_name="RemediationPlan",
                event_type="verify",
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )

            with pytest.raises(CooldownActiveError):
                await repo.approve_incident_atomic(
                    incident_id=inc_id_2,
                    approver="sre_admin",
                    ticket_secret=ticket_secret,
                    action_type="restart_container",
                    target_service=test_service,
                    params={"name": test_service},
                )

            # 9. 对称拒绝 CAS
            await repo.reject_incident_atomic(
                incident_id=inc_id_2, approver="sre_admin", comment="manual handle"
            )
            inc2 = await repo.get_incident(inc_id_2)
            assert inc2 is not None
            assert inc2["status"] == "rejected"

            # 10. 审批超期回收
            r4 = await repo.ingest_firing_alert(
                fingerprint="fp_t31_004",
                starts_at_iso="2026-12-25T10:06:00Z",
                service=test_service,
                severity="warning",
                alert_summary={"alertname": "ExpiredAlert"},
            )
            inc_id_3 = r4["incident_id"]
            created_ids.append(inc_id_3)
            state_3 = dict(state)
            state_3["incident_id"] = inc_id_3
            state_3["status"] = "awaiting_approval"
            await repo.sync_from_state(
                state_3,  # type: ignore[arg-type]
                node_name="RemediationPlan",
                event_type="verify",
                expires_at=datetime.now(UTC) - timedelta(seconds=5),
            )
            reaped = await repo.reap_expired_approvals()
            assert inc_id_3 in reaped
            inc3 = await repo.get_incident(inc_id_3)
            assert inc3 is not None
            assert inc3["status"] == "escalated"

            logs = await repo.get_audit_logs(inc_id)
            assert len(logs) >= 4
        finally:
            async with pool.connection() as conn, conn.cursor() as cur:
                if created_ids:
                    await cur.execute(
                        "DELETE FROM incidents WHERE incident_id = ANY(%s)",
                        (created_ids,),
                    )
                await cur.execute(
                    "DELETE FROM service_cooldowns WHERE target_service = %s",
                    (test_service,),
                )
                await conn.commit()
