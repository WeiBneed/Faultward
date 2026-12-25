"""基于 tiktoken (cl100k_base) 的确定性 Token 预算估算与证据包硬截断器。"""

from __future__ import annotations

import json
from functools import lru_cache

import tiktoken

from sre_agent.graph.state import EvidenceItem

# 进入 CausalVerify 节点的总证据包硬上限（估算 tokens）
MAX_TOTAL_EVIDENCE_TOKENS = 4500

# 各数据源单路证据预算参考上限（估算 tokens）
SOURCE_TOKEN_BUDGETS: dict[str, int] = {
    "prometheus": 1000,
    "loki": 1800,
    "tempo": 1000,
    "docker": 700,
}


@lru_cache(maxsize=1)
def _get_encoding() -> tiktoken.Encoding:
    """懒加载并缓存 cl100k_base 分词器实例。"""
    return tiktoken.get_encoding("cl100k_base")


def estimate_tokens(text: str) -> int:
    """使用 cl100k_base 计算文本的确定性估算 Token 数。"""
    if not text:
        return 0
    return len(_get_encoding().encode(text))


def serialize_evidence_item(item: EvidenceItem) -> str:
    """将单条 EvidenceItem 规范化序列化为紧凑 JSON 字符串。"""
    return json.dumps(
        item.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def estimate_evidence_tokens(item: EvidenceItem) -> int:
    """计算单条证据卡片序列化后的确定性估算 Token 数。"""
    return estimate_tokens(serialize_evidence_item(item))


def _evidence_sort_key(item: EvidenceItem) -> tuple[float, int, str, str]:
    """按 anomaly_score 降序、first_breach_ts 升序（无时间戳置后）、evidence_id 升序排序。"""
    has_ts = 0 if item.first_breach_ts else 1
    ts_str = item.first_breach_ts or ""
    return (-item.anomaly_score, has_ts, ts_str, item.evidence_id)


def truncate_evidence_to_budget(
    evidence: list[EvidenceItem],
    *,
    max_tokens: int = MAX_TOTAL_EVIDENCE_TOKENS,
) -> tuple[list[EvidenceItem], int, int]:
    """按优先级排序并硬截断证据列表，确保总序列化 Token 数 <= max_tokens。

    返回：(retained_items, total_tokens, dropped_count)
    """
    if not evidence:
        return [], 0, 0

    ranked = sorted(evidence, key=_evidence_sort_key)
    retained: list[EvidenceItem] = []
    total_tokens = 0

    for item in ranked:
        item_tokens = estimate_evidence_tokens(item)
        if total_tokens + item_tokens <= max_tokens:
            retained.append(item)
            total_tokens += item_tokens
            continue

        # 若尚未保留任何证据且首条最高分证据本身超限，则剥离 structured_data 降级保留核心摘要
        if not retained:
            slim = item.model_copy(update={"structured_data": {"_truncated": True}})
            slim_tokens = estimate_evidence_tokens(slim)
            if slim_tokens <= max_tokens:
                retained.append(slim)
                total_tokens += slim_tokens

    dropped_count = len(ranked) - len(retained)
    return retained, total_tokens, dropped_count
