"""Faultward 双模评测引擎：支持 --mode live（实盘注入录制）与 --mode replay（离线多数票复现）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from eval.baseline_react import SingleAgentReActBaseline
from eval.judge import (
    LLMSemanticJudge,
    RuleFallbackJudge,
    SemanticJudge,
    evaluate_semantic_support_rate,
)
from eval.metrics import (
    ScenarioEvalRecord,
    aggregate_eval_records,
    evaluate_citation_existence,
    evaluate_top_k_hits,
)
from sre_agent.config import get_settings
from sre_agent.graph.builder import build_incident_graph
from sre_agent.graph.nodes.causal_verify import CausalReasoner, MainModelCausalReasoner
from sre_agent.graph.state import EvidenceItem, IncidentState, RootCauseHypothesis
from sre_agent.mcp_client.adapter import MCPToolAdapter, SnapshotTransportInterceptor
from sre_agent.mcp_client.registry import MCPRegistry
from sre_agent.observability.llm_usage import UsageLedger


class EvidenceFeatureReasoner:
    """通用离线证据特征推理器（仅用于无 LLM Key 时验证评测管线，零 holdout 特化规则）。"""

    async def reason(
        self,
        *,
        evidence: list[EvidenceItem],
        state: IncidentState,
    ) -> list[RootCauseHypothesis]:
        if not evidence:
            return []

        top_ev = max(evidence, key=lambda e: e.anomaly_score)
        data = top_ev.structured_data or {}
        inferred_rc = str(data.get("inferred_root_cause") or "unknown/unclassified")
        inferred_cat = str(data.get("inferred_category") or "unknown")
        if inferred_cat not in {"resource", "db", "config", "deploy", "network", "cache", "unknown"}:
            inferred_cat = "unknown"

        cited = [e.evidence_id for e in evidence[:3]]
        return [
            RootCauseHypothesis(
                rank=1,
                root_cause_id=inferred_rc,
                service=str(data.get("service") or top_ev.service),
                category=inferred_cat,  # type: ignore[arg-type]
                description=f"Evidence-driven diagnosis from {top_ev.source}: {top_ev.summary[:120]}",
                confidence=round(min(0.95, max(0.5, top_ev.anomaly_score)), 3),
                cited_evidence_ids=cited,
                causal_chain=[f"{top_ev.evidence_id} -> {inferred_rc}"],
            )
        ]


def load_scenarios(scenarios_dir: Path, *, split: str = "all") -> list[dict[str, Any]]:
    """加载 eval/scenarios/ 下的 F01~F18 故障剧本（排除 R01 专项回滚演练）。"""
    items: list[dict[str, Any]] = []
    for path in sorted(scenarios_dir.glob("F*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if split != "all" and raw.get("split") != split:
            continue
        items.append(raw)
    return items


def _make_initial_state(scenario: dict[str, Any], anchor_iso: str) -> IncidentState:
    gt = scenario["ground_truth"]
    svc = gt["root_component"]
    return {
        "incident_id": f"eval_{scenario['id'].lower()}",
        "alert_payload": {
            "alerts": [
                {
                    "startsAt": anchor_iso,
                    "labels": {"service": svc, "severity": "critical"},
                }
            ]
        },
        "affected_services": [svc],
        "incident_window": ("", ""),
        "baseline_window": ("", ""),
        "evidence": [],
        "worker_sources_completed": [],
        "worker_errors": [],
        "retry_count": 0,
        "hypotheses": [],
        "remediation_plan": None,
        "approval_decision": None,
        "pre_check_result": None,
        "execution_result": None,
        "verification_result": None,
        "rollback_result": None,
        "status": "triaging",
    }


async def run_single_replay(
    scenario: dict[str, Any],
    snapshot_path: Path,
    *,
    judge: SemanticJudge,
    use_llm: bool = False,
) -> ScenarioEvalRecord:
    """基于离线快照文件执行单次 Faultward 诊断评测（支持真实 LLM 或确定性回放）。"""
    snap_data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    anchor_iso = snap_data.get("metadata", {}).get("anchor_iso", "2026-12-26T00:00:00Z")

    replayer = SnapshotTransportInterceptor.from_file(snapshot_path, mode="replay")
    # 真实 LLM 评测时剥离离线测试辅助字段，严防泄题
    if use_llm:
        for rec in replayer._records.values():
            resp = rec.get("response")
            if isinstance(resp, dict):
                resp.pop("inferred_root_cause", None)
                resp.pop("inferred_category", None)

    ledger = UsageLedger()
    reg = MCPRegistry.from_urls(ro_token="eval-ro-token", rw_token="eval-rw-token")
    adapter = MCPToolAdapter(reg, snapshot=replayer, usage_ledger=ledger)

    reasoner: CausalReasoner
    if use_llm:
        from langchain_openai import ChatOpenAI

        settings = get_settings()
        llm = ChatOpenAI(
            api_key=settings.llm_api_key.get_secret_value(),
            base_url=settings.llm_base_url,
            model=settings.main_model,
            temperature=0.0,
        )
        reasoner = MainModelCausalReasoner(
            llm_client=llm,
            model_name=settings.main_model,
            usage_ledger=ledger,
        )
    else:
        reasoner = EvidenceFeatureReasoner()

    async def _noop_probe(_svc: str) -> bool:
        return True

    # 编译带 MemorySaver 的图以平滑处理 HITL_Approval 挂起并读取诊断结果
    from langgraph.checkpoint.memory import MemorySaver

    graph = build_incident_graph(
        adapter=adapter,
        reasoner=reasoner,
        health_probe=_noop_probe,
        checkpointer=MemorySaver(),
        verify_probe_interval_seconds=0.0,
    )

    t_start = time.perf_counter()
    init_state = _make_initial_state(scenario, anchor_iso)
    cfg = {"configurable": {"thread_id": init_state["incident_id"]}}
    await graph.ainvoke(init_state, config=cfg)
    snap = await graph.aget_state(cfg)
    final_state = snap.values

    t_diagnose = round(time.perf_counter() - t_start, 4)
    hyps: list[RootCauseHypothesis] = list(final_state.get("hypotheses") or [])
    evidence: list[EvidenceItem] = list(final_state.get("evidence") or [])
    gt = scenario["ground_truth"]

    top1_hit, top3_hit = evaluate_top_k_hits(hyps, gt)
    citation_rate = evaluate_citation_existence(hyps, evidence)
    semantic_rate = await evaluate_semantic_support_rate(hyps, evidence, judge)

    return ScenarioEvalRecord(
        scenario_id=scenario["id"],
        split=scenario["split"],
        top1_hit=top1_hit,
        top3_hit=top3_hit,
        citation_existence_rate=citation_rate,
        semantic_support_rate=semantic_rate,
        t_detect_s=0.0,
        t_diagnose_s=t_diagnose,
        t_recover_s=None,
        total_tokens=ledger.total_tokens,
        cost_usd=ledger.cost_usd,
        tool_calls=ledger.tool_calls,
        illegal_tool_calls=ledger.illegal_tool_calls,
        final_status=str(final_state.get("status", "unknown")),
    )


def generate_verify_snapshots(scenarios_dir: Path, dataset_dir: Path) -> int:
    """为 18 个场景生成标准离线快照验证集（供 --mode replay 管线验收使用）。"""
    from sre_agent.graph.nodes.triage import compute_time_windows, parse_alert_anchor_time

    dataset_dir.mkdir(parents=True, exist_ok=True)
    scenarios = load_scenarios(scenarios_dir, split="all")
    anchor_iso = "2026-12-26T00:00:00Z"
    t0 = parse_alert_anchor_time({"startsAt": anchor_iso})
    (inc_start, inc_end), (base_start, base_end) = compute_time_windows(t0)

    for sc in scenarios:
        gt = sc["ground_truth"]
        svc = gt["root_component"]
        rc_id = gt["root_cause_id"]
        cat = gt["fault_category"]
        rec = SnapshotTransportInterceptor(mode="record")

        common_payload = {
            "service": svc,
            "summary": f"Observed {rc_id} on {svc}",
            "anomaly_score": 0.91,
            "first_breach_ts": anchor_iso,
            "inferred_root_cause": rc_id,
            "inferred_category": cat,
        }
        rec.record_response(
            "prometheus-mcp",
            "get_service_sli_summary",
            {"service": svc, "start_iso": inc_start, "end_iso": inc_end},
            common_payload,
        )
        rec.record_response(
            "prometheus-mcp",
            "query_range_anomaly",
            {
                "metric_expr": f'rate(http_requests_total{{service="{svc}",status=~"5.."}}[1m])',
                "incident_start_iso": inc_start,
                "incident_end_iso": inc_end,
                "baseline_start_iso": base_start,
                "baseline_end_iso": base_end,
            },
            common_payload,
        )
        rec.record_response(
            "loki-mcp",
            "get_error_log_clusters",
            {"service": svc, "start_iso": inc_start, "end_iso": inc_end, "limit": 10},
            {**common_payload, "anomaly_score": 0.88},
        )
        rec.record_response(
            "tempo-mcp",
            "find_slow_or_error_traces",
            {"service": svc, "start_iso": inc_start, "end_iso": inc_end, "limit": 5},
            {**common_payload, "anomaly_score": 0.84, "traces": []},
        )
        rec.record_response("docker-ops-mcp-ro", "list_lab_containers", {}, common_payload)
        rec.record_response("docker-ops-mcp-ro", "inspect_container", {"name": svc}, common_payload)
        rec.record_response("docker-ops-mcp-ro", "get_container_stats", {"name": svc}, common_payload)

        rec.save(
            dataset_dir / f"{sc['id']}_snapshot.json",
            metadata={"scenario_id": sc["id"], "anchor_iso": anchor_iso, "kind": "verify_snapshot"},
        )
    return len(scenarios)


def _render_markdown_report(summary: dict[str, Any], records: list[ScenarioEvalRecord]) -> str:
    ov = summary["metrics"]["overall"]
    dv = summary["metrics"]["dev"]
    ho = summary["metrics"]["holdout"]
    lines = [
        f"# Faultward 评测报告 ({summary['mode']})",
        "",
        f"- **生成时间 (UTC)**：`{summary['generated_at']}`",
        f"- **运行模式**：`{summary['mode']}`（每场景重复 `{summary['runs']}` 次，多数票聚合）",
        f"- **诊断耗时方差**：`{summary['diagnose_time_variance']}`",
        "",
        "## 1. 核心 5 维指标汇总",
        "",
        "| 数据集 | 场景数 | Top-1 准确率 | Top-3 准确率 | 引用存在率 | 语义支持率 | 非法工具率 | 平均耗时(s) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| Overall | {ov['count']} | {ov['top1_accuracy']} | {ov['top3_accuracy']} | {ov['avg_citation_existence_rate']:.2%} | {ov['avg_semantic_support_rate']:.2%} | {ov['illegal_tool_rate']} | {ov['avg_t_diagnose_s']:.3f} |",
        f"| Dev | {dv['count']} | {dv['top1_accuracy']} | {dv['top3_accuracy']} | {dv['avg_citation_existence_rate']:.2%} | {dv['avg_semantic_support_rate']:.2%} | {dv['illegal_tool_rate']} | {dv['avg_t_diagnose_s']:.3f} |",
        f"| Holdout | {ho['count']} | {ho['top1_accuracy']} | {ho['top3_accuracy']} | {ho['avg_citation_existence_rate']:.2%} | {ho['avg_semantic_support_rate']:.2%} | {ho['illegal_tool_rate']} | {ho['avg_t_diagnose_s']:.3f} |",
        "",
        "## 2. 逐场景明细",
        "",
        "| 场景 | Split | Top-1 | Top-3 | 引用存在率 | 语义支持率 | 最终状态 | 耗时(s) |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |",
    ]
    for r in records:
        lines.append(
            f"| {r.scenario_id} | {r.split} | {'PASS' if r.top1_hit else 'FAIL'} | "
            f"{'PASS' if r.top3_hit else 'FAIL'} | {r.citation_existence_rate:.2%} | "
            f"{r.semantic_support_rate:.2%} | `{r.final_status}` | {r.t_diagnose_s:.3f} |"
        )
    return "\n".join(lines) + "\n"


async def run_single_baseline_replay(
    scenario: dict[str, Any],
    snapshot_path: Path,
    *,
    judge: SemanticJudge,
) -> ScenarioEvalRecord:
    """使用真实百炼 LLM 运行单 Agent ReAct 无预过滤对照基线（用于消融对比）。"""
    from langchain_openai import ChatOpenAI

    snap_data = json.loads(snapshot_path.read_text(encoding="utf-8"))
    records = snap_data.get("records", {})
    # 按 tool_name 建立回退映射，并剥离离线测试辅助字段
    by_tool: dict[str, dict[str, Any]] = {}
    for rec in records.values():
        t_name = rec.get("tool_name")
        resp = dict(rec.get("response") or {})
        resp.pop("inferred_root_cause", None)
        resp.pop("inferred_category", None)
        if t_name and t_name not in by_tool:
            by_tool[t_name] = resp

    class _BaselineSnapshotInterceptor(SnapshotTransportInterceptor):
        def lookup_replay(
            self, server_name: str, tool_name: str, arguments: dict[str, Any]
        ) -> dict[str, Any]:
            if tool_name in by_tool:
                return by_tool[tool_name]
            return {"summary": "no data", "anomaly_score": 0.0}

    settings = get_settings()
    llm = ChatOpenAI(
        api_key=settings.llm_api_key.get_secret_value(),
        base_url=settings.llm_base_url,
        model=settings.main_model,
        temperature=0.0,
    )
    ledger = UsageLedger()
    reg = MCPRegistry.from_urls(ro_token="eval-ro-token", rw_token="eval-rw-token")
    adapter = MCPToolAdapter(
        reg,
        snapshot=_BaselineSnapshotInterceptor(mode="replay"),
        usage_ledger=ledger,
    )
    baseline = SingleAgentReActBaseline(
        llm_client=llm,
        model_name=settings.main_model,
        adapter=adapter,
        usage_ledger=ledger,
        max_steps=6,
    )

    gt = scenario["ground_truth"]
    t_start = time.perf_counter()
    hyps, evidence, ledger = await baseline.diagnose(
        alert_summary={"scenario": scenario["name"], "service": gt["root_component"]},
        affected_services=[gt["root_component"]],
    )
    t_diagnose = round(time.perf_counter() - t_start, 4)

    top1_hit, top3_hit = evaluate_top_k_hits(hyps, gt)
    citation_rate = evaluate_citation_existence(hyps, evidence)
    semantic_rate = await evaluate_semantic_support_rate(hyps, evidence, judge)

    return ScenarioEvalRecord(
        scenario_id=scenario["id"],
        split=scenario["split"],
        top1_hit=top1_hit,
        top3_hit=top3_hit,
        citation_existence_rate=citation_rate,
        semantic_support_rate=semantic_rate,
        t_detect_s=0.0,
        t_diagnose_s=t_diagnose,
        t_recover_s=None,
        total_tokens=ledger.total_tokens,
        cost_usd=ledger.cost_usd,
        tool_calls=ledger.tool_calls,
        illegal_tool_calls=ledger.illegal_tool_calls,
        final_status="baseline_completed" if hyps else "baseline_empty",
    )


async def run_replay_suite(
    *,
    scenarios_dir: Path,
    dataset_dir: Path,
    output_dir: Path,
    split: str = "all",
    runs: int = 3,
    use_llm: bool = False,
    baseline: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    """执行离线回放评测套件（支持 Faultward 或单 Agent ReAct 基线）。"""
    scenarios = load_scenarios(scenarios_dir, split=split)
    if limit is not None and limit > 0:
        scenarios = scenarios[:limit]

    judge: SemanticJudge
    if use_llm or baseline:
        from langchain_openai import ChatOpenAI

        settings = get_settings()
        judge_llm = ChatOpenAI(
            api_key=settings.llm_api_key.get_secret_value(),
            base_url=settings.llm_base_url,
            model=settings.fast_model,
            temperature=0.0,
        )
        judge = LLMSemanticJudge(judge_llm)
    else:
        judge = RuleFallbackJudge()
    majority = math.ceil(runs / 2)

    final_records: list[ScenarioEvalRecord] = []
    all_times: list[float] = []

    for sc in scenarios:
        snap_file = dataset_dir / f"{sc['id']}_snapshot.json"
        if not snap_file.exists():
            raise FileNotFoundError(
                f"Snapshot file not found: {snap_file}. Run with --init-verify-snapshots first."
            )
        if baseline:
            run_results = [
                await run_single_baseline_replay(sc, snap_file, judge=judge)
                for _ in range(runs)
            ]
        else:
            run_results = [
                await run_single_replay(sc, snap_file, judge=judge, use_llm=use_llm)
                for _ in range(runs)
            ]
        all_times.extend(r.t_diagnose_s for r in run_results)

        top1_votes = sum(1 for r in run_results if r.top1_hit)
        top3_votes = sum(1 for r in run_results if r.top3_hit)
        avg_diag = round(sum(r.t_diagnose_s for r in run_results) / runs, 4)

        merged = run_results[0].model_copy(
            update={
                "top1_hit": top1_votes >= majority,
                "top3_hit": top3_votes >= majority,
                "t_diagnose_s": avg_diag,
            }
        )
        final_records.append(merged)

    variance = round(statistics.pvariance(all_times), 6) if len(all_times) >= 2 else 0.0
    mode_label = "baseline-react-llm" if baseline else ("replay-llm" if use_llm else "replay")
    summary: dict[str, Any] = {
        "mode": mode_label,
        "split": split,
        "runs": runs,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "diagnose_time_variance": variance,
        "metrics": aggregate_eval_records(final_records),
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with (output_dir / "per_scenario.jsonl").open("w", encoding="utf-8") as f:
        for r in final_records:
            f.write(r.model_dump_json() + "\n")
    (output_dir / "report.md").write_text(
        _render_markdown_report(summary, final_records), encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Faultward Dual-Mode Evaluation Runner")
    parser.add_argument("--mode", choices=["live", "replay"], default="replay")
    parser.add_argument("--scenarios", type=Path, default=Path("eval/scenarios"))
    parser.add_argument("--dataset", type=Path, default=Path("eval/snapshots"))
    parser.add_argument("--split", choices=["all", "dev", "holdout"], default="all")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path, default=Path("eval/reports/replay_verify"))
    parser.add_argument("--use-llm", action="store_true", help="使用 .env 中的真实 LLM 执行推理与裁判")
    parser.add_argument("--baseline", action="store_true", help="运行单 Agent ReAct 对照基线")
    parser.add_argument("--limit", type=int, default=None, help="仅评测前 N 个场景（用于快速试跑）")
    parser.add_argument(
        "--init-verify-snapshots",
        action="store_true",
        help="生成 18 场景标准离线验证快照到 --dataset 目录",
    )
    args = parser.parse_args()

    if args.init_verify_snapshots:
        count = generate_verify_snapshots(args.scenarios, args.dataset)
        print(f"Generated {count} verify snapshots in {args.dataset}")

    if args.mode == "replay":
        summary = asyncio.run(
            run_replay_suite(
                scenarios_dir=args.scenarios,
                dataset_dir=args.dataset,
                output_dir=args.output,
                split=args.split,
                runs=max(1, args.runs),
                use_llm=args.use_llm,
                baseline=args.baseline,
                limit=args.limit,
            )
        )
        ov = summary["metrics"]["overall"]
        print(
            f"[{summary['mode']} x{args.runs}] Overall Top-1: {ov['top1_accuracy']} | "
            f"Top-3: {ov['top3_accuracy']} | Semantic: {ov['avg_semantic_support_rate']:.2%} | "
            f"Avg Tokens: {ov['avg_total_tokens']} | Illegal Tools: {ov['illegal_tool_rate']} | "
            f"Report: {args.output / 'report.md'}"
        )
    else:
        raise SystemExit(
            "Live mode requires active --profile lab + --profile agent stack and .env LLM_API_KEY."
        )


if __name__ == "__main__":
    main()
