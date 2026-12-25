"""tempo-mcp Span 独占耗时瀑布摘要器与 Token 预算裁剪单元测试。"""

from __future__ import annotations

from mcp_servers.tempo_mcp.waterfall import (
    MAX_TEMPO_TOKENS,
    _estimate_tokens,
    build_trace_waterfall,
)


def _sample_three_hop_trace() -> dict:
    # 模拟 api-gateway (3040ms) -> order-service (3025ms) -> payment-service (3000ms ERROR)
    t0 = 1_700_000_000_000_000_000
    ms = 1_000_000
    return {
        "batches": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "api-gateway"}}]},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "spanId": "sp_gw",
                                "name": "POST /orders",
                                "startTimeUnixNano": str(t0),
                                "endTimeUnixNano": str(t0 + 3040 * ms),
                                "status": {"code": 2},
                                "attributes": [
                                    {"key": "http.status_code", "value": {"intValue": 504}},
                                    {"key": "unused.noisy.tag", "value": {"stringValue": "drop_me"}},
                                ],
                            }
                        ]
                    }
                ],
            },
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "order-service"}}]},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "spanId": "sp_ord",
                                "parentSpanId": "sp_gw",
                                "name": "create_order",
                                "startTimeUnixNano": str(t0 + 5 * ms),
                                "endTimeUnixNano": str(t0 + 3030 * ms),
                                "status": {"code": 2},
                                "attributes": [],
                            }
                        ]
                    }
                ],
            },
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "payment-service"}}]},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "spanId": "sp_pay",
                                "parentSpanId": "sp_ord",
                                "name": "POST /charge",
                                "startTimeUnixNano": str(t0 + 20 * ms),
                                "endTimeUnixNano": str(t0 + 3020 * ms),
                                "status": {"code": 2},
                                "attributes": [
                                    {"key": "http.status_code", "value": {"intValue": 504}},
                                ],
                            }
                        ]
                    }
                ],
            },
        ]
    }


def test_build_trace_waterfall_identifies_bottleneck_and_strips_noisy_tags() -> None:
    result = build_trace_waterfall("4bf92f3577b34da6a3ce929d0e0e4736", _sample_three_hop_trace())
    assert result["total_duration_ms"] == 3040.0
    assert result["bottleneck_service"] == "payment-service"
    assert result["bottleneck_pct"] > 95.0

    gw_span = next(s for s in result["spans"] if s["span_id"] == "sp_gw")
    assert gw_span["self_time_ms"] == 15.0
    assert "unused.noisy.tag" not in gw_span["attributes"]
    assert gw_span["attributes"]["http.status_code"] == 504
    assert _estimate_tokens(result["spans"]) <= MAX_TEMPO_TOKENS
