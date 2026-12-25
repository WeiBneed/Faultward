"""T3.4 验收测试：DeterministicGate 门控、CausalVerify 后置硬校验/时序惩罚与 RemediationPlan 分流。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sre_agent.graph.nodes.causal_verify import (
    build_causal_verify_node,
    route_after_causal_verify,
    validate_and_score_hypotheses,
)
from sre_agent.graph.nodes.deterministic_gate import (
    deterministic_gate_node,
    route_after_gate,
)
from sre_agent.graph.nodes.remediation_plan import (
    build_remediation_plan_node,
    route_after_remediation_plan,
)
from sre_agent.graph.state import EvidenceItem, IncidentState, RootCauseHypothesis


def _make_evidence(
    evidence_id: str,
    *,
    source: str = "prometheus",
    service: str = "order-service",
    first_breach_ts: str | None = "2026-12-25T10:00:00Z",
    anomaly_score: float = 0.85,
) -> EvidenceItem:
    return EvidenceItem(
        evidence_id=evidence_id,
        source=source,  # type: ignore[arg-type]
        service=service,
        time_range=("2026-12-25T09:55:00Z", "2026-12-25T10:02:00Z"),
        first_breach_ts=first_breach_ts,
        summary=f"Anomaly on {service}",
        raw_ref=f"{source}.query({service})",
        anomaly_score=anomaly_score,
    )


def _base_state(**overrides: object) -> IncidentState:
    state: IncidentState = {
        "incident_id": "inc_20261225_t34001",
        "alert_payload": {},
        "affected_services": ["api-gateway", "order-service"],
        "incident_window": ("2026-12-25T09:55:00Z", "2026-12-25T10:02:00Z"),
        "baseline_window": ("2026-12-25T09:40:00Z", "2026-12-25T09:55:00Z"),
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
        "status": "investigating",
    }
    state.update(overrides)  # type: ignore[typeddict-item]
    return state


@pytest.mark.asyncio
async def test_deterministic_gate_retry_and_insufficient_evidence() -> None:
    """验证有效维度 < 2 时仅发起 1 次缺失维度补采；补采后仍不足则诚实拒答。"""
    # 1. 仅 prometheus 完成且 retry_count=0 -> 触发单次补采，只扇出缺失的 3 路
    s1 = _base_state(
        worker_sources_completed=["prometheus"],
        evidence=[_make_evidence("E-MET-01")],
        retry_count=0,
    )
    out1 = await deterministic_gate_node(s1)
    assert out1 == {"retry_count": 1, "status": "investigating"}
    sends = route_after_gate({**s1, **out1})  # type: ignore[arg-type]
    assert isinstance(sends, list)
    assert {s.node for s in sends} == {"LogsWorker", "TracesWorker", "InfraWorker"}

    # 2. 补采后 retry_count=1 且仍只有 1 路 -> insufficient_evidence
    s2 = _base_state(
        worker_sources_completed=["prometheus"],
        evidence=[_make_evidence("E-MET-01")],
        retry_count=1,
    )
    out2 = await deterministic_gate_node(s2)
    assert out2 == {"status": "insufficient_evidence"}
    assert route_after_gate({**s2, **out2}) == "InsufficientEvidence"  # type: ignore[arg-type]

    # 3. 有效维度 >= 2 -> 放行至 CausalVerify
    s3 = _base_state(
        worker_sources_completed=["prometheus", "loki"],
        evidence=[_make_evidence("E-MET-01"), _make_evidence("E-LOG-01", source="loki")],
    )
    out3 = await deterministic_gate_node(s3)
    assert out3 == {"status": "verifying"}
    assert route_after_gate({**s3, **out3}) == "CausalVerify"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_causal_verify_citation_hard_filter_temporal_penalty_and_threshold() -> None:
    """验证虚构引用硬剔除、时序倒置 0.8x 软惩罚与 < 0.45 诚实拒答。"""
    ev = [
        _make_evidence("E-MET-01", service="payment-service", first_breach_ts="2026-12-25T10:00:00Z"),
        _make_evidence("E-LOG-01", source="loki", service="api-gateway", first_breach_ts="2026-12-25T10:00:45Z"),
    ]

    # 假设 1：全虚构引用 -> 必须整条丢弃
    # 假设 2：api-gateway 晚于 payment-service 45s (> 20s) -> 0.85 * 0.8 = 0.68
    # 假设 3：payment-service 最早异常 -> 保持 0.75，重排后反超成为 rank=1
    raw = [
        RootCauseHypothesis(
            rank=1,
            root_cause_id="fake/hallucination",
            service="payment-service",
            category="unknown",
            description="Hallucinated root cause",
            confidence=0.99,
            cited_evidence_ids=["E-FAKE-99"],
        ),
        RootCauseHypothesis(
            rank=2,
            root_cause_id="deploy/bad_release_regression",
            service="api-gateway",
            category="deploy",
            description="Late symptom on gateway",
            confidence=0.85,
            cited_evidence_ids=["E-LOG-01", "E-FAKE-02"],
        ),
        RootCauseHypothesis(
            rank=3,
            root_cause_id="resource/oom_kill",
            service="payment-service",
            category="resource",
            description="Early OOM on payment-service",
            confidence=0.75,
            cited_evidence_ids=["E-MET-01"],
        ),
    ]

    validated = validate_and_score_hypotheses(raw, ev)
    assert len(validated) == 2
    assert validated[0].root_cause_id == "resource/oom_kill"
    assert validated[0].rank == 1
    assert validated[0].confidence == 0.75
    assert validated[1].root_cause_id == "deploy/bad_release_regression"
    assert validated[1].confidence == 0.68  # 0.85 * 0.8
    assert validated[1].cited_evidence_ids == ["E-LOG-01"]  # E-FAKE-02 已被剔除

    # 测试 < 0.45 诚实拒答
    class _LowConfReasoner:
        async def reason(
            self, *, evidence: list[EvidenceItem], state: IncidentState
        ) -> list[RootCauseHypothesis]:
            return [
                RootCauseHypothesis(
                    rank=1,
                    root_cause_id="unknown/weak",
                    service="payment-service",
                    category="unknown",
                    description="Weak guess",
                    confidence=0.40,
                    cited_evidence_ids=["E-MET-01"],
                )
            ]

    node = build_causal_verify_node(_LowConfReasoner())
    st = _base_state(evidence=ev)
    out = await node(st)
    assert out["status"] == "insufficient_evidence"
    assert route_after_causal_verify({**st, **out}) == "InsufficientEvidence"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_remediation_plan_routing_auto_cooldown_and_manual_only() -> None:
    """验证 auto 白名单进 awaiting_approval、冷却期/高危根因进 manual_required。"""
    hyp_rollback = RootCauseHypothesis(
        rank=1,
        root_cause_id="deploy/bad_release_regression",
        service="order-service",
        category="deploy",
        description="Bad release v2",
        confidence=0.92,
        cited_evidence_ids=["E-MET-01"],
    )

    # 1. 白名单且无冷却 -> rollback_service (is_compensatable=True) -> awaiting_approval
    async def _no_cooldown(_svc: str) -> datetime | None:
        return None

    node_ok = build_remediation_plan_node(cooldown_checker=_no_cooldown)
    s1 = _base_state(hypotheses=[hyp_rollback])
    out1 = await node_ok(s1)
    assert out1["status"] == "awaiting_approval"
    assert out1["remediation_plan"].action_type == "rollback_service"
    assert out1["remediation_plan"].is_compensatable is True
    assert route_after_remediation_plan({**s1, **out1}) == "HITL_Approval"  # type: ignore[arg-type]

    # 2. 命中 10 分钟冷却锁 -> manual_only -> manual_required
    async def _in_cooldown(_svc: str) -> datetime | None:
        return datetime.now(UTC) + timedelta(minutes=8)

    node_cd = build_remediation_plan_node(cooldown_checker=_in_cooldown)
    out2 = await node_cd(s1)
    assert out2["status"] == "manual_required"
    assert out2["remediation_plan"].action_type == "manual_only"
    assert route_after_remediation_plan({**s1, **out2}) == "ManualRequired"  # type: ignore[arg-type]

    # 3. 非白名单高危根因（如 DB 连接池耗尽）-> manual_only -> manual_required
    hyp_db = RootCauseHypothesis(
        rank=1,
        root_cause_id="db/connection_pool_exhaustion",
        service="order-service",
        category="db",
        description="DB pool exhausted",
        confidence=0.88,
        cited_evidence_ids=["E-MET-01"],
    )
    out3 = await node_ok(_base_state(hypotheses=[hyp_db]))
    assert out3["status"] == "manual_required"
    assert out3["remediation_plan"].action_type == "manual_only"
    assert len(out3["remediation_plan"].manual_runbook) >= 3
