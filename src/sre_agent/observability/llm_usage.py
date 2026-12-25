"""LLM Token 消耗成本折算与非法工具调用统计账本。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ModelPricing:
    """每百万输入/输出 Token 的美元单价。"""

    input_per_1m_usd: float
    output_per_1m_usd: float


# 常见 OpenAI 兼容模型参考单价（美元 / 1M tokens）
DEFAULT_MODEL_PRICING: dict[str, ModelPricing] = {
    "gpt-4o-mini": ModelPricing(input_per_1m_usd=0.15, output_per_1m_usd=0.60),
    "gpt-4o": ModelPricing(input_per_1m_usd=2.50, output_per_1m_usd=10.00),
    "gpt-4.1-mini": ModelPricing(input_per_1m_usd=0.40, output_per_1m_usd=1.60),
    "gpt-4.1": ModelPricing(input_per_1m_usd=2.00, output_per_1m_usd=8.00),
    "deepseek-chat": ModelPricing(input_per_1m_usd=0.27, output_per_1m_usd=1.10),
}

_FALLBACK_PRICING = ModelPricing(input_per_1m_usd=1.00, output_per_1m_usd=3.00)


def estimate_llm_cost_usd(
    model: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
    pricing_table: dict[str, ModelPricing] | None = None,
) -> float:
    """按模型单价表折算单次 LLM 调用成本（美元，保留 6 位小数）。"""
    table = pricing_table or DEFAULT_MODEL_PRICING
    pricing = table.get(model, _FALLBACK_PRICING)
    cost = (
        max(prompt_tokens, 0) * pricing.input_per_1m_usd
        + max(completion_tokens, 0) * pricing.output_per_1m_usd
    ) / 1_000_000.0
    return round(cost, 6)


class UsageLedger:
    """单工单或单次评测运行期的 Token、美元成本与工具调用合规账本。"""

    def __init__(self, pricing_table: dict[str, ModelPricing] | None = None) -> None:
        self._pricing_table = pricing_table or DEFAULT_MODEL_PRICING
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.total_tokens: int = 0
        self.cost_usd: float = 0.0
        self.tool_calls: int = 0
        self.illegal_tool_calls: int = 0
        self.by_node: dict[str, dict[str, Any]] = {}
        self.illegal_events: list[dict[str, Any]] = []

    def record_llm_usage(
        self,
        *,
        node_name: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> float:
        """记录单次 LLM 调用的 Token 与折算成本，返回本次调用美元成本。"""
        p_tok = max(int(prompt_tokens), 0)
        c_tok = max(int(completion_tokens), 0)
        call_cost = estimate_llm_cost_usd(
            model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            pricing_table=self._pricing_table,
        )
        self.prompt_tokens += p_tok
        self.completion_tokens += c_tok
        self.total_tokens += p_tok + c_tok
        self.cost_usd = round(self.cost_usd + call_cost, 6)

        node_stat = self.by_node.setdefault(
            node_name, {"tokens": 0, "cost_usd": 0.0, "llm_calls": 0}
        )
        node_stat["tokens"] += p_tok + c_tok
        node_stat["cost_usd"] = round(node_stat["cost_usd"] + call_cost, 6)
        node_stat["llm_calls"] += 1
        return call_cost

    def record_tool_call(
        self,
        *,
        role: str,
        tool_name: str,
        allowed: bool,
        reason: str | None = None,
    ) -> None:
        """记录工具调用，并在越权/非法工具调用时累加 illegal_tool_calls。"""
        self.tool_calls += 1
        if not allowed:
            self.illegal_tool_calls += 1
            self.illegal_events.append(
                {"role": role, "tool_name": tool_name, "reason": reason or "not_allowed"}
            )

    def summary(self) -> dict[str, Any]:
        """导出结构化统计摘要。"""
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "tool_calls": self.tool_calls,
            "illegal_tool_calls": self.illegal_tool_calls,
            "by_node": self.by_node,
        }
