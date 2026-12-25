"""4 路上下文隔离只读 Worker（Metrics / Logs / Traces / Infra），支持超时与单路异常隔离。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol

from sre_agent.graph.state import EvidenceItem
from sre_agent.mcp_client.adapter import MCPToolAdapter
from sre_agent.mcp_client.registry import READONLY_TOOL_WHITELIST, ReadOnlyWorkerRole
from sre_agent.observability.llm_usage import UsageLedger

EvidenceSource = Literal["prometheus", "loki", "tempo", "docker"]

# 角色 -> (数据源名称, 确定性证据编号前缀)
ROLE_META: dict[ReadOnlyWorkerRole, tuple[EvidenceSource, str]] = {
    "metrics": ("prometheus", "E-MET"),
    "logs": ("loki", "E-LOG"),
    "traces": ("tempo", "E-TRC"),
    "infra": ("docker", "E-DOC"),
}


class WorkerToolPlanner(Protocol):
    """Worker 工具调用规划器协议（可插拔确定性规划器或 FAST_MODEL LLM 规划器）。"""

    async def plan_next_call(
        self,
        *,
        role: ReadOnlyWorkerRole,
        worker_input: dict[str, Any],
        history: list[dict[str, Any]],
        allowed_tools: frozenset[str],
    ) -> tuple[str, dict[str, Any]] | None:
        """返回下一轮要调用的 (tool_name, arguments)，返回 None 表示结束采集。"""


class DeterministicWorkerPlanner:
    """确定性默认规划器：按各数据源标准只读诊断路径采集，最多 3 轮，零 LLM 依赖。"""

    async def plan_next_call(
        self,
        *,
        role: ReadOnlyWorkerRole,
        worker_input: dict[str, Any],
        history: list[dict[str, Any]],
        allowed_tools: frozenset[str],
    ) -> tuple[str, dict[str, Any]] | None:
        services: list[str] = worker_input.get("affected_services") or ["order-service"]
        primary_service = services[0]
        inc_start, inc_end = worker_input["incident_window"]
        base_start, base_end = worker_input["baseline_window"]
        turn = len(history)

        if role == "metrics":
            if turn == 0:
                return (
                    "get_service_sli_summary",
                    {
                        "service": primary_service,
                        "start_iso": inc_start,
                        "end_iso": inc_end,
                    },
                )
            if turn == 1:
                return (
                    "query_range_anomaly",
                    {
                        "metric_expr": f'rate(http_requests_total{{service="{primary_service}",status=~"5.."}}[1m])',
                        "incident_start_iso": inc_start,
                        "incident_end_iso": inc_end,
                        "baseline_start_iso": base_start,
                        "baseline_end_iso": base_end,
                    },
                )
            return None

        if role == "logs":
            if turn == 0:
                return (
                    "get_error_log_clusters",
                    {
                        "service": primary_service,
                        "start_iso": inc_start,
                        "end_iso": inc_end,
                        "limit": 10,
                    },
                )
            return None

        if role == "traces":
            if turn == 0:
                return (
                    "find_slow_or_error_traces",
                    {
                        "service": primary_service,
                        "start_iso": inc_start,
                        "end_iso": inc_end,
                        "limit": 5,
                    },
                )
            if turn == 1:
                # 若第 1 轮找到了慢/错 Trace，则第 2 轮拉取首条 Trace 的耗时瀑布
                prev_result = history[0].get("result", {})
                traces = prev_result.get("traces", [])
                if isinstance(traces, list) and traces:
                    first_trace = traces[0]
                    trace_id = (
                        first_trace.get("trace_id") or first_trace.get("traceID")
                        if isinstance(first_trace, dict)
                        else None
                    )
                    if trace_id:
                        return ("get_trace_waterfall", {"trace_id": trace_id})
            return None

        if role == "infra":
            if turn == 0:
                return ("list_lab_containers", {})
            if turn == 1:
                return ("inspect_container", {"name": primary_service})
            if turn == 2:
                return ("get_container_stats", {"name": primary_service})
            return None

        return None


class FastModelWorkerPlanner:
    """基于 FAST_MODEL (temperature=0) 的 LLM 工具规划器，仅向模型暴露本路白名单工具名。"""

    def __init__(
        self,
        *,
        llm_client: Any,
        model_name: str,
        usage_ledger: UsageLedger | None = None,
    ) -> None:
        self._llm = llm_client
        self._model = model_name
        self._ledger = usage_ledger

    async def plan_next_call(
        self,
        *,
        role: ReadOnlyWorkerRole,
        worker_input: dict[str, Any],
        history: list[dict[str, Any]],
        allowed_tools: frozenset[str],
    ) -> tuple[str, dict[str, Any]] | None:
        prompt = (
            f"You are the read-only '{role}' SRE diagnostic worker.\n"
            f"Allowed tools ONLY: {sorted(allowed_tools)}.\n"
            f"Context: {json.dumps(worker_input, ensure_ascii=False)}\n"
            f"Previous tool results count: {len(history)}.\n"
            "Return strict JSON: either {\"done\": true} or "
            "{\"done\": false, \"tool_name\": \"...\", \"arguments\": {...}}."
        )
        response = await self._llm.ainvoke(prompt)
        usage_meta = getattr(response, "usage_metadata", None)
        if self._ledger is not None and isinstance(usage_meta, dict):
            self._ledger.record_llm_usage(
                node_name=f"{role.capitalize()}Worker",
                model=self._model,
                prompt_tokens=int(usage_meta.get("input_tokens", 0)),
                completion_tokens=int(usage_meta.get("output_tokens", 0)),
            )

        content = getattr(response, "content", "")
        if not isinstance(content, str):
            return None
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict) or parsed.get("done") is True:
            return None
        tool_name = parsed.get("tool_name")
        arguments = parsed.get("arguments", {})
        if isinstance(tool_name, str) and isinstance(arguments, dict):
            return tool_name, arguments
        return None


def _build_evidence_item(
    *,
    evidence_id: str,
    source: EvidenceSource,
    service: str,
    time_range: tuple[str, str],
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
) -> EvidenceItem:
    """将单次只读 MCP 工具返回值确定性封装为强类型 EvidenceItem。"""
    raw_score = result.get("anomaly_score", 0.5)
    try:
        anomaly_score = max(0.0, min(1.0, float(raw_score)))
    except (TypeError, ValueError):
        anomaly_score = 0.5

    first_breach_ts = result.get("first_breach_ts")
    if not isinstance(first_breach_ts, str):
        first_breach_ts = None

    summary_raw = result.get("summary")
    if not isinstance(summary_raw, str) or not summary_raw.strip():
        summary_raw = f"{source}.{tool_name}: {json.dumps(result, ensure_ascii=False)}"
    summary = summary_raw[:397] + "..." if len(summary_raw) > 400 else summary_raw

    raw_ref = f"{source}.{tool_name}({json.dumps(arguments, sort_keys=True, ensure_ascii=False)})"

    return EvidenceItem(
        evidence_id=evidence_id,
        source=source,
        service=str(result.get("service") or service),
        time_range=time_range,
        first_breach_ts=first_breach_ts,
        summary=summary,
        raw_ref=raw_ref,
        anomaly_score=anomaly_score,
        structured_data=result,
    )


async def run_readonly_worker(
    worker_input: dict[str, Any],
    *,
    role: ReadOnlyWorkerRole,
    adapter: MCPToolAdapter,
    planner: WorkerToolPlanner,
    timeout_seconds: float = 20.0,
    max_turns: int = 3,
) -> dict[str, Any]:
    """执行单路只读 Worker：受限于 max_turns 轮与 timeout_seconds 秒，异常隔离不崩主图。"""
    source, prefix = ROLE_META[role]
    allowed_tools = READONLY_TOOL_WHITELIST[role]
    services: list[str] = worker_input.get("affected_services") or ["unknown"]
    primary_service = services[0]
    time_range: tuple[str, str] = tuple(worker_input["incident_window"])  # type: ignore[assignment]

    collected: list[EvidenceItem] = []
    history: list[dict[str, Any]] = []
    errors: list[str] = []

    async def _loop() -> None:
        for turn_idx in range(max_turns):
            decision = await planner.plan_next_call(
                role=role,
                worker_input=worker_input,
                history=history,
                allowed_tools=allowed_tools,
            )
            if decision is None:
                break

            tool_name, arguments = decision
            result = await adapter.call_readonly_tool(role, tool_name, arguments)
            history.append({"tool_name": tool_name, "arguments": arguments, "result": result})

            # 严格由 Python 代码确定性分配 evidence_id，严禁 LLM 生成
            evidence_id = f"{prefix}-{turn_idx + 1:02d}"
            item = _build_evidence_item(
                evidence_id=evidence_id,
                source=source,
                service=primary_service,
                time_range=time_range,
                tool_name=tool_name,
                arguments=arguments,
                result=result,
            )
            collected.append(item)

    try:
        await asyncio.wait_for(_loop(), timeout=timeout_seconds)
    except TimeoutError:
        errors.append(f"{role}:TimeoutError:exceeded {timeout_seconds}s")
    except Exception as exc:
        errors.append(f"{role}:{type(exc).__name__}:{exc}")

    return {
        "evidence": collected,
        "worker_sources_completed": [source] if collected else [],
        "worker_errors": errors,
    }


def build_worker_nodes(
    adapter: MCPToolAdapter,
    *,
    planner: WorkerToolPlanner | None = None,
    timeout_seconds: float = 20.0,
    max_turns: int = 3,
) -> dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]]:
    """构造 4 个可直接注册到 LangGraph StateGraph 的只读 Worker 异步节点函数。"""
    active_planner: WorkerToolPlanner = planner or DeterministicWorkerPlanner()

    def _make_node(
        role: ReadOnlyWorkerRole,
    ) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
        async def _node(worker_input: dict[str, Any]) -> dict[str, Any]:
            return await run_readonly_worker(
                worker_input,
                role=role,
                adapter=adapter,
                planner=active_planner,
                timeout_seconds=timeout_seconds,
                max_turns=max_turns,
            )

        _node.__name__ = f"{role}_worker_node"
        return _node

    return {
        "MetricsWorker": _make_node("metrics"),
        "LogsWorker": _make_node("logs"),
        "TracesWorker": _make_node("traces"),
        "InfraWorker": _make_node("infra"),
    }
