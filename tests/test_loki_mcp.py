"""loki-mcp 无状态 Drain3 日志聚类、脱敏与 Token 预算截断单元测试。"""

from __future__ import annotations

from mcp_servers.loki_mcp.clustering import (
    MAX_LOKI_TOKENS,
    cluster_log_entries,
    estimate_tokens,
)
from sre_agent.security.redaction import REDACTED


def test_drain3_clusters_repetitive_errors_and_redacts_secrets() -> None:
    entries = [
        {
            "ts": f"2026-12-25T12:00:{i % 60:02d}Z",
            "level": "ERROR",
            "trace_id": f"{i:032x}",
            "msg": (
                f"ZeroDivisionError in calculate_discount order_id={1000 + i} "
                f"db=postgresql://lab:secretPw{i}@app-postgres:5432/orders"
            ),
        }
        for i in range(100)
    ]
    total, clusters = cluster_log_entries(entries, top_n=10)
    assert total == 100
    assert len(clusters) == 1
    assert clusters[0]["count"] == 100
    assert "secretPw" not in clusters[0]["sample_line"]
    assert REDACTED in clusters[0]["sample_line"]


def test_drain3_is_strictly_stateless_across_calls() -> None:
    first_entries = [
        {"ts": "2026-12-25T12:00:01Z", "level": "ERROR", "trace_id": "a" * 32, "msg": "ErrorAlpha id=1"}
    ]
    second_entries = [
        {"ts": "2026-12-25T12:01:01Z", "level": "ERROR", "trace_id": "b" * 32, "msg": "ErrorBeta id=2"}
    ]
    _, c1 = cluster_log_entries(first_entries)
    _, c2 = cluster_log_entries(second_entries)
    # 每次调用都是全新 Drain3 实例，cluster_id 均从 1 重新开始且模板互不污染
    assert c1[0]["cluster_id"] == 1
    assert c2[0]["cluster_id"] == 1
    assert "ErrorAlpha" not in c2[0]["template"]


def test_cluster_output_respects_hard_token_budget() -> None:
    # 构造 25 种完全不同的超长错误模板，验证输出严格受控于 1,800 估算 tokens
    entries = [
        {
            "ts": "2026-12-25T12:00:01Z",
            "level": "ERROR",
            "trace_id": f"{i:032x}",
            "msg": f"UniqueFaultType_{i}_" + ("detail_segment_" * 40),
        }
        for i in range(25)
    ]
    _, clusters = cluster_log_entries(entries, top_n=20, max_tokens=MAX_LOKI_TOKENS)
    assert len(clusters) < 20
    assert estimate_tokens(clusters) <= MAX_LOKI_TOKENS
