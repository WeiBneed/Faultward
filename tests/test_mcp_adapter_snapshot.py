"""T3.2 验收测试：MCP 客户端权限硬隔离、Snapshot 录制/回放拦截器与 UsageLedger。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from sre_agent.mcp_client.adapter import (
    MCPToolAdapter,
    MCPToolPermissionError,
    SnapshotMissError,
    SnapshotTransportInterceptor,
)
from sre_agent.mcp_client.registry import MCPRegistry
from sre_agent.observability.llm_usage import UsageLedger


def _make_registry() -> MCPRegistry:
    return MCPRegistry.from_urls(
        prometheus_url="http://mcp-prom.local/mcp",
        loki_url="http://mcp-loki.local/mcp",
        tempo_url="http://mcp-tempo.local/mcp",
        docker_ro_url="http://mcp-docker-ro.local/mcp",
        docker_rw_url="http://mcp-docker-rw.local/mcp",
        ro_token="ro-secret-token-t32",
        rw_token="rw-secret-token-t32",
    )


def test_registry_enforces_distinct_tokens_and_valid_roles() -> None:
    """验证 RO/RW Token 必须严格分离，且非法只读角色直接被拒绝。"""
    with pytest.raises(ValueError, match="distinct"):
        MCPRegistry.from_urls(ro_token="same", rw_token="same")

    reg = _make_registry()
    assert reg.get_readonly_endpoint("metrics").server_name == "prometheus-mcp"
    assert reg.get_write_endpoint().server_name == "docker-ops-mcp-rw"

    with pytest.raises(PermissionError):
        reg.get_readonly_endpoint("executor")


@pytest.mark.asyncio
async def test_readonly_worker_permission_isolation_and_ledger() -> None:
    """验证只读 Worker 无法越权调用写工具或跨路工具，且 UsageLedger 准确记账。"""
    reg = _make_registry()
    ledger = UsageLedger()
    adapter = MCPToolAdapter(reg, usage_ledger=ledger)

    # 1. metrics Worker 试图调用写工具 restart_container -> 硬拒绝
    with pytest.raises(MCPToolPermissionError):
        await adapter.call_readonly_tool(
            "metrics", "restart_container", {"name": "order-service"}
        )

    # 2. metrics Worker 试图跨路调用 loki 工具 -> 硬拒绝
    with pytest.raises(MCPToolPermissionError):
        await adapter.call_readonly_tool(
            "metrics", "get_error_log_clusters", {"service": "order-service"}
        )

    # 3. 写接口试图调用不在白名单的危险工具 -> 硬拒绝
    with pytest.raises(MCPToolPermissionError):
        await adapter.call_write_tool("rm_rf_container", {"name": "order-service"})

    assert ledger.illegal_tool_calls == 3
    assert ledger.tool_calls == 3
    assert len(ledger.illegal_events) == 3


@pytest.mark.asyncio
async def test_snapshot_record_and_offline_replay(tmp_path: Path) -> None:
    """验证 record 录制落盘 -> replay 零网络精准离线回放 -> 未命中抛 SnapshotMissError。"""
    reg = _make_registry()
    ledger = UsageLedger()
    captured_auth_headers: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        captured_auth_headers.append(request.headers.get("Authorization", ""))
        body = json.loads(request.content.decode("utf-8"))
        tool_name = body["params"]["name"]
        args = body["params"]["arguments"]
        payload = {
            "jsonrpc": "2.0",
            "id": body["id"],
            "result": {
                "structuredContent": {
                    "tool": tool_name,
                    "service": args.get("service"),
                    "anomaly_score": 0.92,
                }
            },
        }
        return httpx.Response(200, json=payload)

    transport = httpx.MockTransport(_mock_handler)
    recorder = SnapshotTransportInterceptor(mode="record")

    async with httpx.AsyncClient(transport=transport) as client:
        adapter_record = MCPToolAdapter(
            reg, snapshot=recorder, usage_ledger=ledger, http_client=client
        )
        res = await adapter_record.call_readonly_tool(
            "metrics",
            "get_service_sli_summary",
            {"service": "order-service", "start_iso": "2026-12-25T10:00:00Z"},
        )
        assert res["anomaly_score"] == 0.92
        assert captured_auth_headers == ["Bearer ro-secret-token-t32"]
        assert recorder.record_count == 1

    # 落盘快照文件
    snap_file = tmp_path / "F01_snapshot.json"
    recorder.save(snap_file, metadata={"scenario_id": "F01"})
    assert snap_file.exists()

    # 彻底断网（不传 MockTransport，若发真实请求必定失败），使用 replay 模式精准回放
    replayer = SnapshotTransportInterceptor.from_file(snap_file, mode="replay")
    adapter_replay = MCPToolAdapter(reg, snapshot=replayer)

    replayed = await adapter_replay.call_readonly_tool(
        "metrics",
        "get_service_sli_summary",
        {"start_iso": "2026-12-25T10:00:00Z", "service": "order-service"},  # 故意打乱键顺序
    )
    assert replayed == res

    # 回放未命中键必须显式报错，严禁静默伪造
    with pytest.raises(SnapshotMissError):
        await adapter_replay.call_readonly_tool(
            "metrics",
            "get_service_sli_summary",
            {"service": "payment-service"},
        )


def test_usage_ledger_llm_cost_calculation() -> None:
    """验证 LLM Token 累加与按模型单价表折算美元成本。"""
    ledger = UsageLedger()
    c1 = ledger.record_llm_usage(
        node_name="MetricsWorker",
        model="gpt-4o-mini",
        prompt_tokens=1000,
        completion_tokens=500,
    )
    c2 = ledger.record_llm_usage(
        node_name="CausalVerify",
        model="gpt-4o",
        prompt_tokens=4000,
        completion_tokens=1000,
    )
    assert c1 > 0
    assert c2 > c1
    summary = ledger.summary()
    assert summary["total_tokens"] == 6500
    assert summary["cost_usd"] == round(c1 + c2, 6)
    assert set(summary["by_node"].keys()) == {"MetricsWorker", "CausalVerify"}
