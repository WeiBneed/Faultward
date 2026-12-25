"""Loki 日志的无状态 Drain3 在线模板聚类、脱敏与 Token 预算截断器。"""

from __future__ import annotations

import json
import re
from typing import Any

import tiktoken
from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig

from sre_agent.security.redaction import redact_text

ERROR_LEVELS = frozenset({"FATAL", "CRITICAL", "ERROR", "WARN", "WARNING"})
MAX_SAMPLE_CHARS = 500
MAX_LOKI_TOKENS = 1800

_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_HEX_ID_RE = re.compile(r"\b[0-9a-fA-F]{16,32}\b")
_NUM_ASSIGN_RE = re.compile(r"(?<=[=:\s])\d+(?:\.\d+)?\b")

_ENCODING = tiktoken.get_encoding("cl100k_base")


def estimate_tokens(obj: Any) -> int:
    """使用 tiktoken (cl100k_base) 对序列化 JSON 做确定性 Token 预算估算。"""
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return len(_ENCODING.encode(text))


def _new_stateless_miner() -> TemplateMiner:
    """每次请求创建全新的内存 Drain3 实例，严禁跨请求共享聚类树。"""
    config = TemplateMinerConfig()
    config.drain_depth = 4
    config.drain_sim_th = 0.5
    config.drain_max_children = 100
    config.profiling_enabled = False
    return TemplateMiner(persistence_handler=None, config=config)


def _normalize_for_drain(text: str) -> str:
    """在送入 Drain3 前执行脱敏与高频动态字段归一化。"""
    masked = redact_text(text)
    masked = _ISO_TS_RE.sub("<TS>", masked)
    masked = _UUID_RE.sub("<UUID>", masked)
    masked = _IPV4_RE.sub("<IP>", masked)
    masked = _HEX_ID_RE.sub("<HEX>", masked)
    masked = _NUM_ASSIGN_RE.sub("<NUM>", masked)
    return masked


def _truncate_line(text: str, max_chars: int = MAX_SAMPLE_CHARS) -> str:
    """对单条脱敏日志样本做硬字符截断，避免长堆栈刷爆上下文。"""
    cleaned = redact_text(text).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3] + "..."


def cluster_log_entries(
    entries: list[dict[str, Any]],
    *,
    top_n: int = 10,
    max_tokens: int = MAX_LOKI_TOKENS,
) -> tuple[int, list[dict[str, Any]]]:
    """对日志列表执行错误级别优先筛选、无状态 Drain3 聚类与 Token 硬预算裁剪。"""
    if not entries:
        return 0, []

    # 优先保留 ERROR/WARNING 级别日志；若为 0 条则回退采样最近 20 条 INFO 日志
    error_entries = [
        e for e in entries if str(e.get("level", "")).upper() in ERROR_LEVELS
    ]
    selected_entries = error_entries if error_entries else entries[-20:]
    total_matched = len(selected_entries)

    miner = _new_stateless_miner()
    clusters_map: dict[int, dict[str, Any]] = {}

    for entry in selected_entries:
        raw_msg = str(entry.get("msg", "") or entry.get("line", ""))
        if not raw_msg.strip():
            continue
        ts = str(entry.get("ts", ""))
        level = str(entry.get("level", "INFO")).upper()
        trace_id = str(entry.get("trace_id", ""))

        normalized = _normalize_for_drain(raw_msg)
        result = miner.add_log_message(normalized)
        cid = int(result["cluster_id"])
        template = str(result["template_mined"])

        if cid not in clusters_map:
            clusters_map[cid] = {
                "cluster_id": cid,
                "level": level,
                "count": 1,
                "template": template,
                "first_seen": ts,
                "last_seen": ts,
                "sample_trace_id": trace_id,
                "sample_line": _truncate_line(raw_msg),
            }
        else:
            item = clusters_map[cid]
            item["count"] += 1
            item["template"] = template
            if ts and (not item["first_seen"] or ts < item["first_seen"]):
                item["first_seen"] = ts
            if ts and (not item["last_seen"] or ts > item["last_seen"]):
                item["last_seen"] = ts

    ranked = sorted(clusters_map.values(), key=lambda c: c["count"], reverse=True)[:top_n]

    # 按 cl100k_base 预算硬截断，确保单次工具返回不超过 1,800 估算 tokens
    budgeted: list[dict[str, Any]] = []
    for cluster in ranked:
        candidate = [*budgeted, cluster]
        if estimate_tokens(candidate) > max_tokens and budgeted:
            break
        budgeted = candidate

    return total_matched, budgeted
