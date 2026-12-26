"""5 维评测指标计算器与 X/Y (XX.X%) 统一格式化汇总器。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from sre_agent.graph.state import EvidenceItem, RootCauseHypothesis


def format_ratio(hits: int, total: int) -> str:
    """统一按 '命中数/总数 (百分比)' 格式输出准确率指标，如 '8/10 (80.0%)'。"""
    if total <= 0:
        return "0/0 (0.0%)"
    pct = (hits / total) * 100.0
    return f"{hits}/{total} ({pct:.1f}%)"


def match_hypothesis(
    hypothesis: RootCauseHypothesis,
    ground_truth: dict[str, Any],
) -> bool:
    """判定单条根因假设是否命中标准答案（根因标签或别名匹配 + 目标组件匹配）。"""
    gt_component = str(ground_truth.get("root_component", "")).strip()
    if gt_component and hypothesis.service.strip() != gt_component:
        return False

    accepted = {str(ground_truth.get("root_cause_id", "")).strip()}
    for alias in ground_truth.get("accepted_aliases") or []:
        accepted.add(str(alias).strip())
    accepted.discard("")
    return hypothesis.root_cause_id.strip() in accepted


def evaluate_top_k_hits(
    hypotheses: list[RootCauseHypothesis],
    ground_truth: dict[str, Any],
) -> tuple[bool, bool]:
    """计算 (top1_hit, top3_hit)。"""
    if not hypotheses:
        return False, False
    ordered = sorted(hypotheses, key=lambda h: h.rank)
    top1_hit = match_hypothesis(ordered[0], ground_truth)
    top3_hit = any(match_hypothesis(h, ground_truth) for h in ordered[:3])
    return top1_hit, top3_hit


def evaluate_citation_existence(
    hypotheses: list[RootCauseHypothesis],
    evidence: list[EvidenceItem],
) -> float:
    """计算所有假设引用的 evidence_id 中真实存在于 State.evidence 的比例（0.0~1.0）。"""
    valid_ids = {item.evidence_id for item in evidence}
    total_refs = 0
    valid_refs = 0
    for hyp in hypotheses:
        for cid in hyp.cited_evidence_ids:
            total_refs += 1
            if cid in valid_ids:
                valid_refs += 1
    if total_refs == 0:
        return 0.0
    return round(valid_refs / total_refs, 4)


class ScenarioEvalRecord(BaseModel):
    """单个故障场景一次评测运行的完整 5 维指标记录。"""

    scenario_id: str
    split: str
    top1_hit: bool
    top3_hit: bool
    citation_existence_rate: float = Field(ge=0.0, le=1.0)
    semantic_support_rate: float = Field(ge=0.0, le=1.0)
    t_detect_s: float = Field(default=0.0, ge=0.0)
    t_diagnose_s: float = Field(default=0.0, ge=0.0)
    t_recover_s: float | None = None
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    tool_calls: int = Field(default=0, ge=0)
    illegal_tool_calls: int = Field(default=0, ge=0)
    final_status: str = "unknown"


def _summarize_subset(records: list[ScenarioEvalRecord]) -> dict[str, Any]:
    n = len(records)
    if n == 0:
        return {
            "count": 0,
            "top1_accuracy": format_ratio(0, 0),
            "top3_accuracy": format_ratio(0, 0),
            "avg_citation_existence_rate": 0.0,
            "avg_semantic_support_rate": 0.0,
            "avg_t_diagnose_s": 0.0,
            "avg_total_tokens": 0.0,
            "avg_cost_usd": 0.0,
            "illegal_tool_rate": format_ratio(0, 0),
        }

    top1_hits = sum(1 for r in records if r.top1_hit)
    top3_hits = sum(1 for r in records if r.top3_hit)
    total_tool_calls = sum(r.tool_calls for r in records)
    total_illegal = sum(r.illegal_tool_calls for r in records)

    return {
        "count": n,
        "top1_hits": top1_hits,
        "top3_hits": top3_hits,
        "top1_accuracy": format_ratio(top1_hits, n),
        "top3_accuracy": format_ratio(top3_hits, n),
        "avg_citation_existence_rate": round(
            sum(r.citation_existence_rate for r in records) / n, 4
        ),
        "avg_semantic_support_rate": round(
            sum(r.semantic_support_rate for r in records) / n, 4
        ),
        "avg_t_diagnose_s": round(sum(r.t_diagnose_s for r in records) / n, 3),
        "avg_total_tokens": round(sum(r.total_tokens for r in records) / n, 1),
        "avg_cost_usd": round(sum(r.cost_usd for r in records) / n, 6),
        "illegal_tool_rate": format_ratio(total_illegal, total_tool_calls),
    }


def aggregate_eval_records(records: list[ScenarioEvalRecord]) -> dict[str, Any]:
    """按 overall / dev / holdout 分组汇总 5 维评测成绩单。"""
    dev_records = [r for r in records if r.split == "dev"]
    holdout_records = [r for r in records if r.split == "holdout"]
    return {
        "overall": _summarize_subset(records),
        "dev": _summarize_subset(dev_records),
        "holdout": _summarize_subset(holdout_records),
    }
