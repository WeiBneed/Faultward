"""Prometheus 时序指标的除零安全 Z-score 突变检测与摘要压缩器。"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

_EPSILON = 1e-6


class SignalSummary(BaseModel):
    """单条指标在基线窗与故障窗对比后的统计摘要。"""

    metric: str
    baseline_avg: float
    incident_avg: float
    peak: float
    delta_pct: float | None = None
    z_score: float
    first_breach_ts: str | None = None
    is_anomalous: bool


def _to_iso_utc(ts_seconds: float) -> str:
    """将 Unix 秒级时间戳转为 ISO8601 UTC 字符串。"""
    return datetime.fromtimestamp(ts_seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def summarize_metric_series(
    metric_name: str,
    baseline_points: list[tuple[float, float]],
    incident_points: list[tuple[float, float]],
) -> SignalSummary:
    """对比基线窗与故障窗采样点，计算 Z-score、突变百分比与首次越界时间。"""
    base_vals = [v for _, v in baseline_points if not math.isnan(v) and not math.isinf(v)]
    inc_pairs = [(ts, v) for ts, v in incident_points if not math.isnan(v) and not math.isinf(v)]

    if not inc_pairs:
        return SignalSummary(
            metric=metric_name,
            baseline_avg=0.0,
            incident_avg=0.0,
            peak=0.0,
            delta_pct=None,
            z_score=0.0,
            first_breach_ts=None,
            is_anomalous=False,
        )

    inc_vals = [v for _, v in inc_pairs]
    inc_avg = sum(inc_vals) / len(inc_vals)

    if base_vals:
        base_avg = sum(base_vals) / len(base_vals)
        variance = sum((v - base_avg) ** 2 for v in base_vals) / len(base_vals)
        base_std = math.sqrt(variance)
    else:
        base_avg = 0.0
        base_std = 0.0

    # 选择偏离基线均值最远的点作为峰值（同时兼顾突增与跌零如 pg_up 1->0）
    peak = max(inc_vals, key=lambda v: abs(v - base_avg))

    # 除零保护：当基线恒定（如正常期 5xx 恒为 0）时避免除以 0
    if base_std > _EPSILON:
        z_score = abs(peak - base_avg) / base_std
    elif abs(peak - base_avg) > _EPSILON:
        z_score = 10.0
    else:
        z_score = 0.0

    delta_pct: float | None
    if abs(base_avg) > _EPSILON:
        delta_pct = round(((inc_avg - base_avg) / abs(base_avg)) * 100.0, 2)
    else:
        delta_pct = None

    # 查找故障窗内首次突破基线 ±2σ 阈值的时间戳（用于因果时序验证）
    threshold = 2.0 * base_std if base_std > _EPSILON else _EPSILON
    first_breach_ts: str | None = None
    for ts, val in inc_pairs:
        if abs(val - base_avg) > threshold:
            first_breach_ts = _to_iso_utc(ts)
            break

    is_anomalous = z_score >= 2.5 or (delta_pct is not None and abs(delta_pct) >= 20.0)
    return SignalSummary(
        metric=metric_name,
        baseline_avg=round(base_avg, 4),
        incident_avg=round(inc_avg, 4),
        peak=round(peak, 4),
        delta_pct=delta_pct,
        z_score=round(min(z_score, 100.0), 3),
        first_breach_ts=first_breach_ts,
        is_anomalous=is_anomalous,
    )


def compress_signals(
    summaries: list[SignalSummary],
    *,
    top_k: int = 8,
) -> tuple[list[dict[str, Any]], str]:
    """保留 Top-K 最异常指标，将平稳指标折叠为单行统计说明。"""
    anomalous = sorted(
        [s for s in summaries if s.is_anomalous],
        key=lambda s: s.z_score,
        reverse=True,
    )
    normal_count = len(summaries) - len(anomalous)
    selected = [s.model_dump() for s in anomalous[:top_k]]
    collapsed_note = (
        f"{normal_count} signals within normal baseline (<20% delta, z_score < 2.5)"
    )
    return selected, collapsed_note
