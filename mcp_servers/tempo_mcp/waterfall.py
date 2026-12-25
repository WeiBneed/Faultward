"""Tempo OTLP Trace 解析器：计算各 Span 独占耗时（Self-Time）、瓶颈定位与 Token 预算裁剪。"""

from __future__ import annotations

import json
from typing import Any

import tiktoken

from sre_agent.security.redaction import redact_text

MAX_TEMPO_TOKENS = 1000
_ENCODING = tiktoken.get_encoding("cl100k_base")

# 仅保留对根因定位有高价值的 Span 属性，剥离冗长框架元数据
_KEEP_ATTR_KEYS = frozenset(
    {
        "http.status_code",
        "http.response.status_code",
        "http.method",
        "http.request.method",
        "http.route",
        "http.url",
        "url.full",
        "db.system",
        "db.statement",
        "exception.type",
        "exception.message",
        "error",
        "cache.miss",
    }
)


def _extract_attr_value(val_obj: dict[str, Any]) -> Any:
    """从 OTLP AnyValue 结构中提取 Python 标量值。"""
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in val_obj:
            return val_obj[key]
    return str(val_obj)


def _parse_attributes(attrs: list[dict[str, Any]] | None, *, filter_keys: bool) -> dict[str, Any]:
    """解析 OTLP 属性数组，按需过滤高信号键并执行敏感信息脱敏。"""
    parsed: dict[str, Any] = {}
    for item in attrs or []:
        key = str(item.get("key", ""))
        if filter_keys and key not in _KEEP_ATTR_KEYS:
            continue
        raw_val = _extract_attr_value(item.get("value", {}))
        if isinstance(raw_val, str):
            parsed[key] = redact_text(raw_val)[:200]
        else:
            parsed[key] = raw_val
    return parsed


def _estimate_tokens(obj: Any) -> int:
    """使用 tiktoken (cl100k_base) 估算 JSON 序列化后的 Token 数。"""
    return len(_ENCODING.encode(json.dumps(obj, ensure_ascii=False, separators=(",", ":"))))


def build_trace_waterfall(
    trace_id: str,
    tempo_payload: dict[str, Any],
    *,
    max_tokens: int = MAX_TEMPO_TOKENS,
) -> dict[str, Any]:
    """将 Tempo 返回的 OTLP Trace JSON 压缩为带独占耗时占比与瓶颈标注的紧凑瀑布摘要。"""
    raw_spans: list[dict[str, Any]] = []

    for batch in tempo_payload.get("batches", []):
        res_attrs = _parse_attributes(
            batch.get("resource", {}).get("attributes"), filter_keys=False
        )
        service_name = str(res_attrs.get("service.name", "unknown"))

        for scope_span in batch.get("scopeSpans", []):
            for span in scope_span.get("spans", []):
                start_ns = int(span.get("startTimeUnixNano", 0))
                end_ns = int(span.get("endTimeUnixNano", start_ns))
                duration_ms = max((end_ns - start_ns) / 1_000_000.0, 0.0)
                status_obj = span.get("status", {})
                status_code = status_obj.get("code", 0)
                is_error = status_code in (2, "STATUS_CODE_ERROR", "ERROR")

                attrs = _parse_attributes(span.get("attributes"), filter_keys=True)
                # 若 Span 附带异常事件，提取首个异常类型与消息
                for event in span.get("events", []):
                    if event.get("name") == "exception":
                        ev_attrs = _parse_attributes(event.get("attributes"), filter_keys=True)
                        attrs.update(ev_attrs)
                        is_error = True
                        break

                raw_spans.append(
                    {
                        "span_id": str(span.get("spanId", "")),
                        "parent_span_id": span.get("parentSpanId") or None,
                        "service": service_name,
                        "operation": str(span.get("name", "")),
                        "start_ns": start_ns,
                        "duration_ms": round(duration_ms, 2),
                        "status": "ERROR" if is_error else "OK",
                        "attributes": attrs,
                    }
                )

    if not raw_spans:
        return {
            "trace_id": trace_id,
            "total_duration_ms": 0.0,
            "bottleneck_service": None,
            "bottleneck_pct": 0.0,
            "spans": [],
        }

    # 计算每个父 Span 下所有直接子 Span 的耗时之和，推导自身独占耗时 (Self-Time)
    children_duration: dict[str, float] = {}
    for sp in raw_spans:
        pid = sp["parent_span_id"]
        if pid:
            children_duration[pid] = children_duration.get(pid, 0.0) + sp["duration_ms"]

    total_duration_ms = max(sp["duration_ms"] for sp in raw_spans) or 1.0
    enriched: list[dict[str, Any]] = []
    for sp in sorted(raw_spans, key=lambda x: x["start_ns"]):
        child_sum = children_duration.get(sp["span_id"], 0.0)
        self_time_ms = max(sp["duration_ms"] - child_sum, 0.0)
        self_pct = round((self_time_ms / total_duration_ms) * 100.0, 2)
        enriched.append(
            {
                "span_id": sp["span_id"],
                "parent_span_id": sp["parent_span_id"],
                "service": sp["service"],
                "operation": sp["operation"],
                "duration_ms": sp["duration_ms"],
                "self_time_ms": round(self_time_ms, 2),
                "self_time_pct": self_pct,
                "status": sp["status"],
                "attributes": sp["attributes"],
            }
        )

    # 定位独占耗时最高的瓶颈服务
    bottleneck = max(enriched, key=lambda x: x["self_time_ms"])

    # 按 Token 硬预算裁剪 Span（优先保留报错或高独占耗时 Span）
    prioritized = sorted(
        enriched,
        key=lambda x: (x["status"] == "ERROR", x["self_time_ms"]),
        reverse=True,
    )
    kept: list[dict[str, Any]] = []
    for sp in prioritized:
        candidate = [*kept, sp]
        if _estimate_tokens(candidate) > max_tokens and kept:
            break
        kept = candidate

    return {
        "trace_id": trace_id,
        "total_duration_ms": round(total_duration_ms, 2),
        "bottleneck_service": bottleneck["service"],
        "bottleneck_pct": bottleneck["self_time_pct"],
        "spans": kept,
    }
