"""单 Agent ReAct 无预过滤对照基线（用于与 Faultward 多 Agent 架构做消融对比）。"""

from __future__ import annotations

import json
from typing import Any

from sre_agent.graph.state import EvidenceItem, RootCauseHypothesis
from sre_agent.mcp_client.adapter import MCPToolAdapter, MCPToolPermissionError
from sre_agent.mcp_client.registry import READONLY_TOOL_WHITELIST, ReadOnlyWorkerRole
from sre_agent.observability.llm_usage import UsageLedger

# 工具名 -> 对应只读角色（单 Agent 基线将全部只读工具混在同一个上下文中）
_TOOL_TO_ROLE: dict[str, ReadOnlyWorkerRole] = {
    tool: role
    for role, tools in READONLY_TOOL_WHITELIST.items()
    for tool in tools
}


class SingleAgentReActBaseline:
    """无 4 路上下文隔离、无 4,500-token 硬截断、无后置引用硬校验的单 Agent ReAct 基线。"""

    def __init__(
        self,
        *,
        llm_client: Any,
        model_name: str,
        adapter: MCPToolAdapter,
        usage_ledger: UsageLedger | None = None,
        max_steps: int = 8,
    ) -> None:
        self._llm = llm_client
        self._model = model_name
        self._adapter = adapter
        self._ledger = usage_ledger or UsageLedger()
        self._max_steps = max_steps

    async def diagnose(
        self,
        *,
        alert_summary: dict[str, Any],
        affected_services: list[str],
    ) -> tuple[list[RootCauseHypothesis], list[EvidenceItem], UsageLedger]:
        """在单一扁平上下文中循环执行 ReAct 工具调用并直接输出原始根因假设。"""
        observations: list[dict[str, Any]] = []
        raw_evidence: list[EvidenceItem] = []

        for step in range(self._max_steps):
            prompt = (
                "You are a single-agent ReAct SRE troubleshooter.\n"
                f"Available tools: {sorted(_TOOL_TO_ROLE.keys())}\n"
                f"Alert: {json.dumps(alert_summary, ensure_ascii=False)}\n"
                f"Services: {affected_services}\n"
                f"Observations so far: {json.dumps(observations, ensure_ascii=False)}\n"
                'Return JSON: either {"action": "tool", "tool_name": "...", "arguments": {...}} '
                'or {"action": "final", "hypotheses": [...]}'
            )
            resp = await self._llm.ainvoke(prompt)
            usage = getattr(resp, "usage_metadata", None)
            if isinstance(usage, dict):
                self._ledger.record_llm_usage(
                    node_name="BaselineReAct",
                    model=self._model,
                    prompt_tokens=int(usage.get("input_tokens", usage.get("prompt_tokens", 0))),
                    completion_tokens=int(
                        usage.get("output_tokens", usage.get("completion_tokens", 0))
                    ),
                )

            content = getattr(resp, "content", "")
            if not isinstance(content, str):
                break
            cleaned = content.strip()
            if cleaned.startswith("```"):
                cleaned = "\n".join(
                    ln for ln in cleaned.splitlines() if not ln.strip().startswith("```")
                ).strip()
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError:
                break

            if parsed.get("action") == "final":
                hyps: list[RootCauseHypothesis] = []
                for item in parsed.get("hypotheses", []):
                    try:
                        hyps.append(RootCauseHypothesis.model_validate(item))
                    except Exception:
                        continue
                return hyps, raw_evidence, self._ledger

            if parsed.get("action") == "tool":
                tool_name = str(parsed.get("tool_name", ""))
                args = parsed.get("arguments") or {}
                role = _TOOL_TO_ROLE.get(tool_name)
                if role is None:
                    self._ledger.record_tool_call(
                        role="baseline_react",
                        tool_name=tool_name,
                        allowed=False,
                        reason="unknown_or_write_tool",
                    )
                    observations.append({"tool": tool_name, "error": "permission_denied"})
                    continue
                try:
                    result = await self._adapter.call_readonly_tool(role, tool_name, args)
                    observations.append({"tool": tool_name, "result": result})
                    raw_evidence.append(
                        EvidenceItem(
                            evidence_id=f"BASE-{step + 1:02d}",
                            source="prometheus" if role == "metrics" else ("loki" if role == "logs" else ("tempo" if role == "traces" else "docker")),
                            service=affected_services[0] if affected_services else "unknown",
                            time_range=("", ""),
                            summary=json.dumps(result, ensure_ascii=False)[:390],
                            raw_ref=f"baseline.{tool_name}",
                            anomaly_score=0.5,
                            structured_data=result,
                        )
                    )
                except MCPToolPermissionError as exc:
                    observations.append({"tool": tool_name, "error": str(exc)})

        return [], raw_evidence, self._ledger
