"""MCP streamable-http 客户端适配器与 passthrough | record | replay 快照拦截器。"""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Literal

import httpx

from sre_agent.mcp_client.registry import MCPEndpointConfig, MCPRegistry
from sre_agent.observability.llm_usage import UsageLedger

SnapshotMode = Literal["passthrough", "record", "replay"]


class MCPToolPermissionError(PermissionError):
    """Worker 试图调用非白名单工具或跨权限域工具时抛出。"""


class MCPTransportError(RuntimeError):
    """MCP HTTP 传输层返回非 200 状态或 JSON-RPC 错误时抛出。"""


class SnapshotMissError(KeyError):
    """replay 模式下未在快照文件中找到对应工具调用缓存键时抛出。"""


def build_snapshot_key(
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> str:
    """计算确定性快照缓存键：server_name::tool_name::sha256(canonical_args)。"""
    canonical = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{server_name}::{tool_name}::{digest}"


class SnapshotTransportInterceptor:
    """支持 passthrough / record / replay 三种模式的确定性 MCP 响应快照拦截器。"""

    def __init__(
        self,
        mode: SnapshotMode = "passthrough",
        records: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.mode: SnapshotMode = mode
        self._records: dict[str, dict[str, Any]] = dict(records or {})

    @classmethod
    def from_file(
        cls,
        path: str | Path,
        *,
        mode: SnapshotMode = "replay",
    ) -> SnapshotTransportInterceptor:
        """从磁盘 JSON 快照文件加载离线回放数据。"""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        records = data.get("records", data) if isinstance(data, dict) else {}
        return cls(mode=mode, records=records)

    def save(self, path: str | Path, *, metadata: dict[str, Any] | None = None) -> None:
        """将录制到的工具调用快照落盘为规范化 JSON 文件。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "metadata": metadata or {},
            "records": self._records,
        }
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def lookup_replay(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """在 replay 模式下按缓存键读取离线快照；未命中直接抛出 SnapshotMissError。"""
        key = build_snapshot_key(server_name, tool_name, arguments)
        if key not in self._records:
            raise SnapshotMissError(
                f"Snapshot cache miss in replay mode for key='{key}' "
                f"(server={server_name}, tool={tool_name})"
            )
        return self._records[key]["response"]

    def record_response(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        response: dict[str, Any],
    ) -> None:
        """在 record 模式下保存单次工具调用的请求参数与响应结果。"""
        key = build_snapshot_key(server_name, tool_name, arguments)
        self._records[key] = {
            "server_name": server_name,
            "tool_name": tool_name,
            "arguments": arguments,
            "response": response,
        }

    @property
    def record_count(self) -> int:
        return len(self._records)


class MCPToolAdapter:
    """面向 LangGraph 节点的统一 MCP 客户端，强制执行 RO/RW 权限硬隔离与快照拦截。"""

    def __init__(
        self,
        registry: MCPRegistry,
        *,
        snapshot: SnapshotTransportInterceptor | None = None,
        usage_ledger: UsageLedger | None = None,
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._registry = registry
        self._snapshot = snapshot or SnapshotTransportInterceptor(mode="passthrough")
        self._ledger = usage_ledger
        self._timeout = timeout_seconds
        self._external_client = http_client

    async def call_readonly_tool(
        self,
        worker_role: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """供 4 个只读 Worker 调用：严格校验角色与工具白名单，物理阻断越权或写工具调用。"""
        try:
            endpoint = self._registry.get_readonly_endpoint(worker_role)
        except PermissionError as exc:
            if self._ledger is not None:
                self._ledger.record_tool_call(
                    role=worker_role, tool_name=tool_name, allowed=False, reason=str(exc)
                )
            raise MCPToolPermissionError(str(exc)) from exc

        if tool_name not in endpoint.allowed_tools:
            reason = (
                f"Worker '{worker_role}' is not allowed to call tool '{tool_name}' "
                f"(allowed: {sorted(endpoint.allowed_tools)})"
            )
            if self._ledger is not None:
                self._ledger.record_tool_call(
                    role=worker_role, tool_name=tool_name, allowed=False, reason=reason
                )
            raise MCPToolPermissionError(reason)

        if self._ledger is not None:
            self._ledger.record_tool_call(role=worker_role, tool_name=tool_name, allowed=True)

        return await self._invoke_endpoint(endpoint, tool_name, arguments)

    async def call_write_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """仅供确定性执行节点（ExecuteAction / Rollback）调用受控写 MCP。"""
        endpoint = self._registry.get_write_endpoint()
        if tool_name not in endpoint.allowed_tools:
            reason = f"Write tool '{tool_name}' is not in WRITE_TOOL_WHITELIST"
            if self._ledger is not None:
                self._ledger.record_tool_call(
                    role="executor", tool_name=tool_name, allowed=False, reason=reason
                )
            raise MCPToolPermissionError(reason)

        if self._ledger is not None:
            self._ledger.record_tool_call(role="executor", tool_name=tool_name, allowed=True)

        return await self._invoke_endpoint(endpoint, tool_name, arguments)

    async def _invoke_endpoint(
        self,
        endpoint: MCPEndpointConfig,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """执行快照拦截（replay/record）或真实 streamable-http JSON-RPC tools/call。"""
        if self._snapshot.mode == "replay":
            return self._snapshot.lookup_replay(endpoint.server_name, tool_name, arguments)

        result = await self._post_jsonrpc_tool_call(endpoint, tool_name, arguments)
        if self._snapshot.mode == "record":
            self._snapshot.record_response(endpoint.server_name, tool_name, arguments, result)
        return result

    async def _post_jsonrpc_tool_call(
        self,
        endpoint: MCPEndpointConfig,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """向 streamable-http MCP 端点发送标准 JSON-RPC 2.0 tools/call 请求。"""
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
        headers = {
            "Authorization": f"Bearer {endpoint.bearer_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

        if self._external_client is not None:
            resp = await self._external_client.post(
                endpoint.url, json=rpc_payload, headers=headers
            )
        else:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(endpoint.url, json=rpc_payload, headers=headers)

        if resp.status_code != 200:
            raise MCPTransportError(
                f"MCP server '{endpoint.server_name}' returned HTTP {resp.status_code}: {resp.text[:200]}"
            )

        body = resp.json()
        if "error" in body:
            raise MCPTransportError(
                f"MCP JSON-RPC error from '{endpoint.server_name}': {body['error']}"
            )

        return _extract_mcp_tool_result(body.get("result", {}))


def _extract_mcp_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    """解析 MCP tools/call 返回结构：优先读取 structuredContent，否则解析 text JSON。"""
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]

    content = result.get("content", [])
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "")
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                    return {"value": parsed}
                except json.JSONDecodeError:
                    return {"text": text}
    return result
