"""CausalVerify 节点：主模型根因推理 + 引用 ID 存在性硬校验 + 时序倒置 0.8x 软惩罚 + 诚实拒答。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from sre_agent.graph.budget import MAX_TOTAL_EVIDENCE_TOKENS, truncate_evidence_to_budget
from sre_agent.graph.state import EvidenceItem, IncidentState, RootCauseHypothesis
from sre_agent.observability.llm_usage import UsageLedger

# 诚实拒答置信度门限
CONFIDENCE_THRESHOLD = 0.45
# 因果时序容忍窗口（秒）与倒置软惩罚系数
TEMPORAL_TOLERANCE_SECONDS = 20.0
TEMPORAL_PENALTY_FACTOR = 0.8


class CausalReasoner(Protocol):
    """根因推理器协议（可插拔 MAIN_MODEL 推理器或测试 Mock 推理器）。"""

    async def reason(
        self,
        *,
        evidence: list[EvidenceItem],
        state: IncidentState,
    ) -> list[RootCauseHypothesis]:
        """根据截断后的结构化证据包输出候选 Top-3 根因假设。"""


class MainModelCausalReasoner:
    """基于 MAIN_MODEL (temperature=0) 的结构化根因推理器。"""

    def __init__(
        self,
        *,
        llm_client: Any,
        model_name: str,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self._llm = llm_client
        self._model = model_name
        self._ledger = usage_ledger

    async def reason(
        self,
        *,
        evidence: list[EvidenceItem],
        state: IncidentState,
    ) -> list[RootCauseHypothesis]:
        evidence_json = json.dumps(
            [e.model_dump(mode="json") for e in evidence],
            ensure_ascii=False,
        )
        prompt = (
            "You are a senior SRE root-cause analyst. Analyze the evidence cards below "
            "and output ONLY a valid JSON object (no markdown fences, no extra text) "
            'with the exact structure: {"hypotheses": [...]}.\n'
            "Each item in hypotheses MUST have these exact fields:\n"
            '- "rank": integer (1, 2, or 3)\n'
            '- "root_cause_id": string in "<category>/<snake_case>" format '
            "(e.g. resource/oom_killed, resource/cpu_saturation, resource/worker_pool_exhaustion, "
            "resource/disk_full, db/connection_pool_exhaustion, db/slow_query_missing_index, "
            "db/lock_contention, db/instance_down, config/bad_env_db_url, config/bad_upstream_route, "
            "deploy/bad_release_regression, config/schema_mismatch, network/downstream_latency_cascade, "
            "network/downstream_reset_peer, network/retry_storm, cache/redis_down, "
            "cache/stampede_miss_spike, cache/redis_oom_noeviction)\n"
            '- "service": exact root component name from the evidence\n'
            '- "category": one of ["resource", "db", "config", "deploy", "network", "cache", "unknown"]\n'
            '- "description": concise root-cause explanation\n'
            '- "confidence": float between 0.0 and 1.0\n'
            '- "cited_evidence_ids": non-empty list of EXACT evidence_id strings from the evidence below\n'
            '- "causal_chain": list of short causal step strings\n'
            f"Affected services: {state.get('affected_services', [])}\n"
            f"Evidence cards:\n{evidence_json}"
        )
        response = await self._llm.ainvoke(prompt)
        usage_meta = getattr(response, "usage_metadata", None)
        if self._ledger is not None and isinstance(usage_meta, dict):
            self._ledger.record_llm_usage(
                node_name="CausalVerify",
                model=self._model,
                prompt_tokens=int(usage_meta.get("input_tokens", 0)),
                completion_tokens=int(usage_meta.get("output_tokens", 0)),
            )

        content = getattr(response, "content", "")
        if not isinstance(content, str):
            return []
        cleaned_text = content.strip()
        if cleaned_text.startswith("```"):
            lines = cleaned_text.splitlines()
            cleaned_text = "\n".join(
                ln for ln in lines if not ln.strip().startswith("```")
            ).strip()
        try:
            parsed = json.loads(cleaned_text)
        except json.JSONDecodeError:
            return []

        raw_list = parsed.get("hypotheses", []) if isinstance(parsed, dict) else []
        results: list[RootCauseHypothesis] = []
        for item in raw_list:
            try:
                results.append(RootCauseHypothesis.model_validate(item))
            except Exception:
                continue
        return results


def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def validate_and_score_hypotheses(
    hypotheses: list[RootCauseHypothesis],
    evidence: list[EvidenceItem],
) -> list[RootCauseHypothesis]:
    """后置确定性硬校验器：
    1. 剔除不在 State.evidence 中的虚构 cited_evidence_ids，引用为空的假设整条丢弃；
    2. 若假设目标服务的最早异常时间晚于全局最早异常时间 > 20s，执行 0.8x 时序软惩罚；
    3. 按 confidence 降序重排并截取 Top-3。
    """
    valid_ids = {item.evidence_id for item in evidence}

    # 计算每个服务的最早异常时间与全局最早异常时间
    service_earliest: dict[str, datetime] = {}
    for item in evidence:
        dt = _parse_iso_utc(item.first_breach_ts)
        if dt is None:
            continue
        prev = service_earliest.get(item.service)
        if prev is None or dt < prev:
            service_earliest[item.service] = dt

    global_earliest = min(service_earliest.values()) if service_earliest else None

    cleaned: list[RootCauseHypothesis] = []
    for hyp in hypotheses:
        # 1. 引用存在性硬校验
        real_citations = list(dict.fromkeys(cid for cid in hyp.cited_evidence_ids if cid in valid_ids))
        if not real_citations:
            continue

        # 2. 因果时序软惩罚
        adjusted_conf = hyp.confidence
        svc_ts = service_earliest.get(hyp.service)
        if svc_ts is not None and global_earliest is not None:
            lag_seconds = (svc_ts - global_earliest).total_seconds()
            if lag_seconds > TEMPORAL_TOLERANCE_SECONDS:
                adjusted_conf = round(adjusted_conf * TEMPORAL_PENALTY_FACTOR, 3)

        cleaned.append(
            hyp.model_copy(
                update={
                    "cited_evidence_ids": real_citations,
                    "confidence": adjusted_conf,
                }
            )
        )

    # 3. 按校验后的置信度降序重排并重新赋 rank (1..3)
    cleaned.sort(key=lambda h: (-h.confidence, h.rank))
    top3: list[RootCauseHypothesis] = []
    for idx, hyp in enumerate(cleaned[:3], start=1):
        top3.append(hyp.model_copy(update={"rank": idx}))
    return top3


def build_causal_verify_node(
    reasoner: CausalReasoner,
    *,
    max_evidence_tokens: int = MAX_TOTAL_EVIDENCE_TOKENS,
) -> Callable[[IncidentState], Awaitable[dict[str, Any]]]:
    """构造 CausalVerify 异步图节点。"""

    async def causal_verify_node(state: IncidentState) -> dict[str, Any]:
        # 进入推理前强制执行 4,500 tokens 硬截断
        retained, _total_tokens, _dropped = truncate_evidence_to_budget(
            list(state.get("evidence", [])),
            max_tokens=max_evidence_tokens,
        )
        if not retained:
            return {"hypotheses": [], "status": "insufficient_evidence"}

        raw_hypotheses = await reasoner.reason(evidence=retained, state=state)
        validated = validate_and_score_hypotheses(raw_hypotheses, retained)

        if not validated or validated[0].confidence < CONFIDENCE_THRESHOLD:
            return {"hypotheses": validated, "status": "insufficient_evidence"}

        return {"hypotheses": validated, "status": "verifying"}

    return causal_verify_node


def route_after_causal_verify(state: IncidentState) -> str:
    """CausalVerify 出口路由：置信度不足或无有效假设走 InsufficientEvidence，否则进 RemediationPlan。"""
    if state.get("status") == "insufficient_evidence":
        return "InsufficientEvidence"
    return "RemediationPlan"
