"""prometheus-mcp 除零安全 Z-score 压缩器与工具契约单元测试。"""

from __future__ import annotations

import pytest

from mcp_servers.prometheus_mcp.compressor import compress_signals, summarize_metric_series
from mcp_servers.prometheus_mcp.server import _validate_window


def test_zscore_zero_division_protection_for_flat_baseline() -> None:
    # 正常期 5xx 恒为 0（标准差 = 0），故障期突增至 0.96
    baseline = [(1700000000.0 + i * 5, 0.0) for i in range(10)]
    incident = [
        (1700000100.0, 0.0),
        (1700000105.0, 0.85),
        (1700000110.0, 0.96),
    ]
    summary = summarize_metric_series("error_rate_5xx_ratio", baseline, incident)
    assert summary.is_anomalous is True
    assert summary.z_score == 10.0
    assert summary.peak == 0.96
    assert summary.delta_pct is None
    assert summary.first_breach_ts is not None


def test_zscore_detects_drop_to_zero_like_pg_up() -> None:
    baseline = [(1700000000.0 + i * 5, 1.0) for i in range(10)]
    incident = [(1700000100.0, 1.0), (1700000105.0, 0.0), (1700000110.0, 0.0)]
    summary = summarize_metric_series("pg_up", baseline, incident)
    assert summary.is_anomalous is True
    assert summary.peak == 0.0
    assert summary.z_score == 10.0


def test_compress_signals_truncates_top_k_and_folds_normal() -> None:
    normal = summarize_metric_series(
        "cpu_normal",
        [(1700000000.0, 20.0), (1700000005.0, 21.0)],
        [(1700000100.0, 20.5), (1700000105.0, 21.2)],
    )
    anomalies = [
        summarize_metric_series(
            f"metric_{i}",
            [(1700000000.0, 10.0), (1700000005.0, 11.0)],
            [(1700000100.0, 10.0 + (i + 5) * 5.0)],
        )
        for i in range(10)
    ]
    selected, collapsed = compress_signals([normal, *anomalies], top_k=8)
    assert len(selected) == 8
    assert selected[0]["z_score"] >= selected[-1]["z_score"]
    assert "1 signals within normal baseline" in collapsed


def test_validate_window_rejects_excessive_span() -> None:
    with pytest.raises(ValueError, match="不得超过 6 小时"):
        _validate_window("2026-12-25T00:00:00Z", "2026-12-25T07:00:00Z")
