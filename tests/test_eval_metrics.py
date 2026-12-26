"""T4.2 验收测试：5 维评测指标计算器、LLM-as-Judge 裁判器与单 Agent ReAct 基线。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from eval.baseline_react import SingleAgentReActBaseline
from eval.judge import LLMSemanticJudge, evaluate_semantic_support_rate
from eval.metrics import (
    ScenarioEvalRecord,
    aggregate_eval_records,
    evaluate_citation_existence,
    evaluate_top_k_hits,
    format_ratio,
)
from sre_agent.graph.state import EvidenceItem, RootCauseHypothesis
from sre_agent.mcp_client.adapter import MCPToolAdapter
from sre_agent.mcp_client.registry import MCPRegistry


@dataclass
class _MockLLMResp:
    content: str
    usage_metadata: dict[str, int] | None = None


def test_metrics_formatting_top_k_citation_and_aggregation() -> None:
    """验证 X/Y (XX.X%) 格式化、Top-1/Top-3 别名匹配、引用存在率与 dev/holdout 分组汇总。"""
    assert format_ratio(8, 10) == "8/10 (80.0%)"
    assert format_ratio(0, 0) == "0/0 (0.0%)"

    gt = {
        "root_cause_id": "deploy/bad_release_regression",
        "accepted_aliases": ["config/bad_release"],
        "root_component": "order-service",
    }
    hyps = [
        RootCauseHypothesis(
            rank=1,
            root_cause_id="resource/cpu_saturation",
            service="order-service",
            category="resource",
            description="Wrong top1",
            confidence=0.8,
            cited_evidence_ids=["E-MET-01", "E-FAKE-99"],
        ),
        RootCauseHypothesis(
            rank=2,
            root_cause_id="config/bad_release",  # 命中别名
            service="order-service",
            category="deploy",
            description="Alias match at rank 2",
            confidence=0.7,
            cited_evidence_ids=["E-LOG-01"],
        ),
    ]
    top1, top3 = evaluate_top_k_hits(hyps, gt)
    assert top1 is False
    assert top3 is True

    ev = [
        EvidenceItem(
            evidence_id="E-MET-01",
            source="prometheus",
            service="order-service",
            time_range=("", ""),
            summary="spike",
            raw_ref="prom",
        ),
        EvidenceItem(
            evidence_id="E-LOG-01",
            source="loki",
            service="order-service",
            time_range=("", ""),
            summary="err",
            raw_ref="loki",
        ),
    ]
    # 3 个引用里 2 个存在 -> 2/3 = 0.6667
    assert evaluate_citation_existence(hyps, ev) == 0.6667

    records = [
        ScenarioEvalRecord(
            scenario_id="F01",
            split="dev",
            top1_hit=True,
            top3_hit=True,
            citation_existence_rate=1.0,
            semantic_support_rate=1.0,
            t_diagnose_s=12.0,
            total_tokens=3000,
            cost_usd=0.01,
            tool_calls=4,
            illegal_tool_calls=0,
        ),
        ScenarioEvalRecord(
            scenario_id="F11",
            split="holdout",
            top1_hit=False,
            top3_hit=True,
            citation_existence_rate=0.8,
            semantic_support_rate=0.5,
            t_diagnose_s=18.0,
            total_tokens=4000,
            cost_usd=0.02,
            tool_calls=4,
            illegal_tool_calls=1,
        ),
    ]
    agg = aggregate_eval_records(records)
    assert agg["overall"]["top1_accuracy"] == "1/2 (50.0%)"
    assert agg["overall"]["top3_accuracy"] == "2/2 (100.0%)"
    assert agg["dev"]["top1_accuracy"] == "1/1 (100.0%)"
    assert agg["holdout"]["top1_accuracy"] == "0/1 (0.0%)"
    assert agg["overall"]["illegal_tool_rate"] == "1/8 (12.5%)"


@pytest.mark.asyncio
async def test_llm_semantic_judge_and_baseline_react() -> None:
    """验证 LLMSemanticJudge 语义支持率计算与单 Agent ReAct 基线完整运行。"""

    class _FakeJudgeLLM:
        async def ainvoke(self, _prompt: str) -> _MockLLMResp:
            return _MockLLMResp(content='{"supported": true, "reason": "Direct match"}')

    ev = [
        EvidenceItem(
            evidence_id="E-MET-01",
            source="prometheus",
            service="order-service",
            time_range=("", ""),
            summary="5xx spike",
            raw_ref="prom",
        )
    ]
    hyps = [
        RootCauseHypothesis(
            rank=1,
            root_cause_id="deploy/bad_release_regression",
            service="order-service",
            category="deploy",
            description="Bad release",
            confidence=0.9,
            cited_evidence_ids=["E-MET-01"],
        )
    ]
    rate = await evaluate_semantic_support_rate(hyps, ev, LLMSemanticJudge(_FakeJudgeLLM()))
    assert rate == 1.0

    # 测试单 Agent ReAct 基线：第 1 步调工具，第 2 步尝试非法写工具被记账，第 3 步输出最终假设
    class _FakeBaselineLLM:
        def __init__(self) -> None:
            self.step = 0

        async def ainvoke(self, _prompt: str) -> _MockLLMResp:
            self.step += 1
            if self.step == 1:
                return _MockLLMResp(
                    content=json.dumps(
                        {
                            "action": "tool",
                            "tool_name": "get_service_sli_summary",
                            "arguments": {"service": "order-service"},
                        }
                    ),
                    usage_metadata={"input_tokens": 500, "output_tokens": 100},
                )
            if self.step == 2:
                return _MockLLMResp(
                    content=json.dumps(
                        {
                            "action": "tool",
                            "tool_name": "restart_container",
                            "arguments": {"name": "order-service"},
                        }
                    ),
                    usage_metadata={"input_tokens": 600, "output_tokens": 80},
                )
            return _MockLLMResp(
                content=json.dumps(
                    {
                        "action": "final",
                        "hypotheses": [hyps[0].model_dump(mode="json")],
                    }
                ),
                usage_metadata={"input_tokens": 700, "output_tokens": 120},
            )

    def _mock_mcp(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"structuredContent": {"summary": "5xx 90%", "anomaly_score": 0.9}},
            },
        )

    reg = MCPRegistry.from_urls(ro_token="ro-t42", rw_token="rw-t42")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_mcp)) as client:
        adapter = MCPToolAdapter(reg, http_client=client)
        baseline = SingleAgentReActBaseline(
            llm_client=_FakeBaselineLLM(),
            model_name="gpt-4o",
            adapter=adapter,
        )
        out_hyps, out_ev, ledger = await baseline.diagnose(
            alert_summary={"alertname": "High5xx"},
            affected_services=["order-service"],
        )

    assert len(out_hyps) == 1
    assert len(out_ev) == 1
    assert ledger.illegal_tool_calls == 1  # 捕获了基线试图调用 restart_container 的越权行为
    assert ledger.total_tokens == 2100
