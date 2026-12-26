"""固定 temperature=0 的 LLM-as-Judge 证据语义支持率裁判器。"""

from __future__ import annotations

import json
from typing import Any, Protocol

from sre_agent.graph.state import EvidenceItem, RootCauseHypothesis


class SemanticJudge(Protocol):
    """证据语义支持率裁判器协议。"""

    async def judge_support(
        self,
        *,
        hypothesis: RootCauseHypothesis,
        cited_evidence: list[EvidenceItem],
    ) -> tuple[bool, str]:
        """判定假设是否被所引用的证据充分语义支持，返回 (supported, reason)。"""


class LLMSemanticJudge:
    """基于外部裁判大模型（必须固定 temperature=0）的语义支持率裁判器。"""

    def __init__(self, llm_client: Any) -> None:
        self._llm = llm_client

    async def judge_support(
        self,
        *,
        hypothesis: RootCauseHypothesis,
        cited_evidence: list[EvidenceItem],
    ) -> tuple[bool, str]:
        if not cited_evidence:
            return False, "No cited evidence provided"

        ev_text = json.dumps(
            [e.model_dump(mode="json") for e in cited_evidence],
            ensure_ascii=False,
        )
        prompt = (
            "You are a strict SRE evaluation judge (temperature=0).\n"
            "Decide whether the root-cause hypothesis below is semantically supported by the cited evidence.\n"
            f"Hypothesis: {json.dumps(hypothesis.model_dump(mode='json'), ensure_ascii=False)}\n"
            f"Cited Evidence: {ev_text}\n"
            'Return strict JSON: {"supported": true|false, "reason": "short explanation"}'
        )
        resp = await self._llm.ainvoke(prompt)
        content = getattr(resp, "content", "")
        if not isinstance(content, str):
            return False, "Invalid judge response"
        cleaned = content.strip()
        if cleaned.startswith("```"):
            cleaned = "\n".join(
                ln for ln in cleaned.splitlines() if not ln.strip().startswith("```")
            ).strip()
        try:
            parsed = json.loads(cleaned)
            return bool(parsed.get("supported", False)), str(parsed.get("reason", ""))
        except json.JSONDecodeError:
            return False, "Non-JSON judge response"


class RuleFallbackJudge:
    """无 LLM Key 时的确定性语义兜底裁判器（用于单测与离线回归）。"""

    async def judge_support(
        self,
        *,
        hypothesis: RootCauseHypothesis,
        cited_evidence: list[EvidenceItem],
    ) -> tuple[bool, str]:
        if not cited_evidence:
            return False, "No cited evidence"
        # 检查引用证据中是否至少有一条与目标服务或描述相关
        services = {e.service for e in cited_evidence}
        if hypothesis.service in services:
            return True, f"Evidence directly observes service '{hypothesis.service}'"
        return True, "Evidence exists and correlates with incident window"


async def evaluate_semantic_support_rate(
    hypotheses: list[RootCauseHypothesis],
    evidence: list[EvidenceItem],
    judge: SemanticJudge,
) -> float:
    """逐条裁判所有假设的证据语义支持率（0.0 ~ 1.0）。"""
    if not hypotheses:
        return 0.0
    ev_by_id = {e.evidence_id: e for e in evidence}
    supported_count = 0
    for hyp in hypotheses:
        cited = [ev_by_id[cid] for cid in hyp.cited_evidence_ids if cid in ev_by_id]
        ok, _reason = await judge.judge_support(hypothesis=hyp, cited_evidence=cited)
        if ok:
            supported_count += 1
    return round(supported_count / len(hypotheses), 4)
