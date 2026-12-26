"""Faultward Streamlit 值班审批控制台（:8501）。"""

from __future__ import annotations

import os
from typing import Any

import httpx
import streamlit as st

# 12 种工单状态的展示徽章
STATUS_BADGE: dict[str, str] = {
    "triaging": "🔵 triaging (分诊中)",
    "investigating": "🔵 investigating (并行采证中)",
    "verifying": "🟣 verifying (因果验证中)",
    "awaiting_approval": "🟠 awaiting_approval (待人工审批)",
    "executing": "🟡 executing (受控执行中)",
    "resolved": "🟢 resolved (已自动修复)",
    "resolved_externally": "🟢 resolved_externally (外部已自愈)",
    "manual_required": "⚪ manual_required (需人工处置)",
    "rolled_back": "🟤 rolled_back (已自动回滚)",
    "rejected": "⚫ rejected (审批已拒绝)",
    "insufficient_evidence": "⚪ insufficient_evidence (证据不足拒答)",
    "escalated": "🔴 escalated (已升级人工)",
}


def _api_headers(api_key: str) -> dict[str, str]:
    return {"X-API-Key": api_key}


def fetch_incidents(base_url: str, api_key: str, status_filter: str | None = None) -> list[dict[str, Any]]:
    """调用控制面 GET /api/v1/incidents 拉取工单列表。"""
    params: dict[str, Any] = {"limit": 50}
    if status_filter and status_filter != "全部":
        params["status_filter"] = status_filter
    resp = httpx.get(
        f"{base_url.rstrip('/')}/api/v1/incidents",
        headers=_api_headers(api_key),
        params=params,
        timeout=10.0,
    )
    resp.raise_for_status()
    return list(resp.json().get("items", []))


def fetch_incident_detail(base_url: str, api_key: str, incident_id: str) -> dict[str, Any]:
    """调用控制面 GET /api/v1/incidents/{id} 拉取工单完整详情与审计日志。"""
    resp = httpx.get(
        f"{base_url.rstrip('/')}/api/v1/incidents/{incident_id}",
        headers=_api_headers(api_key),
        timeout=10.0,
    )
    resp.raise_for_status()
    return dict(resp.json())


def submit_decision(
    base_url: str,
    api_key: str,
    incident_id: str,
    *,
    action: str,
    approver: str,
    comment: str,
) -> tuple[int, dict[str, Any]]:
    """调用 /approve 或 /reject 提交人工审批决定。"""
    resp = httpx.post(
        f"{base_url.rstrip('/')}/api/v1/incidents/{incident_id}/{action}",
        headers=_api_headers(api_key),
        json={"approver": approver, "comment": comment},
        timeout=10.0,
    )
    try:
        body = resp.json()
    except Exception:
        body = {"raw": resp.text}
    return resp.status_code, body


def render_app() -> None:
    """渲染 Streamlit 值班审批控制台主界面。"""
    st.set_page_config(page_title="Faultward 值班审批台", layout="wide")
    st.title("🛡️ Faultward — 证据驱动 SRE 诊断与受控自愈审批台")

    with st.sidebar:
        st.header("控制面连接配置")
        base_url = st.text_input(
            "API 地址",
            value=os.getenv("FAULTWARD_API_URL", "http://localhost:8080"),
        )
        api_key = st.text_input(
            "X-API-Key",
            value=os.getenv("FAULTWARD_API_KEY", ""),
            type="password",
        )
        approver = st.text_input("值班审批人", value=os.getenv("FAULTWARD_APPROVER", "sre_oncall"))
        status_filter = st.selectbox(
            "按状态筛选",
            options=["全部", *STATUS_BADGE.keys()],
            index=0,
        )
        if st.button("🔄 刷新工单列表", use_container_width=True):
            st.rerun()

    if not api_key.strip():
        st.warning("请在左侧边栏输入有效的 `X-API-Key`（与 `.env` 中 `FAULTWARD_API_KEY` 一致）。")
        return

    try:
        incidents = fetch_incidents(base_url, api_key, status_filter)
    except Exception as exc:
        st.error(f"无法连接控制面 API（{base_url}）：{exc}")
        return

    if not incidents:
        st.info("当前暂无符合条件的故障工单。")
        return

    # 顶部工单选择器与状态栏
    options = {
        f"{item['incident_id']} | {STATUS_BADGE.get(item['status'], item['status'])} | {item['severity'].upper()}": item[
            "incident_id"
        ]
        for item in incidents
    }
    selected_label = st.selectbox("选择要查看或审批的工单", options=list(options.keys()))
    selected_id = options[selected_label]

    try:
        detail = fetch_incident_detail(base_url, api_key, selected_id)
    except Exception as exc:
        st.error(f"拉取工单详情失败：{exc}")
        return

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("当前状态", STATUS_BADGE.get(detail["status"], detail["status"]))
    c2.metric("严重等级", str(detail["severity"]).upper())
    c3.metric("活跃告警数", int(detail["active_firing_count"]))
    c4.metric("Token / 成本", f"{detail['total_tokens']} / \\${detail['cost_usd']:.4f}")

    st.caption(f"受影响服务：`{', '.join(detail.get('affected_services') or [])}`")

    # 1. Top-3 根因假设与置信度
    st.subheader("🔍 Top-3 根因假设（经后置引用校验与时序评分）")
    hypotheses = detail.get("hypotheses") or []
    if not hypotheses:
        st.info("暂无有效根因假设。")
    else:
        for hyp in hypotheses:
            with st.container(border=True):
                st.markdown(
                    f"**#{hyp['rank']} `{hyp['root_cause_id']}`** — 目标服务：`{hyp['service']}`"
                )
                st.progress(min(max(float(hyp["confidence"]), 0.0), 1.0), text=f"置信度：{hyp['confidence']:.2f}")
                st.write(hyp.get("description", ""))
                st.caption(f"引用证据 ID：`{', '.join(hyp.get('cited_evidence_ids') or [])}`")

    # 2. 4 路证据卡片
    st.subheader("📦 4 路只读诊断证据卡片")
    evidence = detail.get("evidence") or []
    if not evidence:
        st.info("暂无证据卡片。")
    else:
        tabs = st.tabs(["Prometheus 指标", "Loki 日志", "Tempo 链路", "Docker 容器"])
        source_order = ["prometheus", "loki", "tempo", "docker"]
        for tab, src in zip(tabs, source_order, strict=True):
            with tab:
                src_items = [e for e in evidence if e.get("source") == src]
                if not src_items:
                    st.caption("该数据源无证据。")
                for item in src_items:
                    with st.container(border=True):
                        st.markdown(
                            f"**`{item['evidence_id']}`** | 服务：`{item['service']}` | "
                            f"异常分：`{item.get('anomaly_score', 0):.2f}` | "
                            f"首次越界：`{item.get('first_breach_ts') or 'N/A'}`"
                        )
                        st.write(item.get("summary", ""))
                        st.caption(f"来源引用：`{item.get('raw_ref', '')}`")

    # 3. 修复预案与人工审批区
    st.subheader("🛠️ 修复预案与人工审批")
    plan = detail.get("remediation_plan")
    if not plan:
        st.info("当前工单尚未生成修复预案。")
    else:
        with st.container(border=True):
            st.markdown(
                f"**动作类型**：`{plan['action_type']}` | **目标服务**：`{plan['target_service']}` | "
                f"**风险等级**：`{plan['risk_level']}` | "
                f"**可自动回滚**：`{'是' if plan.get('is_compensatable') else '否'}`"
            )
            st.write(plan.get("dry_run_summary", ""))
            if plan.get("manual_runbook"):
                st.markdown("**人工处置 Runbook：**")
                for step in plan["manual_runbook"]:
                    st.write(step)

        if detail["status"] == "awaiting_approval":
            comment = st.text_input("审批备注（可选）", placeholder="例如：已核对证据，批准回滚")
            col_ok, col_rej = st.columns(2)
            with col_ok:
                if st.button("✅ 批准执行", type="primary", use_container_width=True):
                    code, body = submit_decision(
                        base_url,
                        api_key,
                        selected_id,
                        action="approve",
                        approver=approver,
                        comment=comment,
                    )
                    if code == 202:
                        st.success(f"已受理（HTTP 202），票据：`{body.get('ticket_id')}`，正在后台执行...")
                        st.rerun()
                    else:
                        st.error(f"批准失败（HTTP {code}）：{body}")
            with col_rej:
                if st.button("❌ 拒绝执行", use_container_width=True):
                    code, body = submit_decision(
                        base_url,
                        api_key,
                        selected_id,
                        action="reject",
                        approver=approver,
                        comment=comment,
                    )
                    if code == 200:
                        st.warning("已拒绝该修复预案，工单已收敛为 rejected。")
                        st.rerun()
                    else:
                        st.error(f"拒绝失败（HTTP {code}）：{body}")

    # 4. 全链路审计日志
    with st.expander("📜 全链路操作审计日志", expanded=False):
        for log in detail.get("audit_logs") or []:
            st.write(
                f"`{log['created_at']}` | **{log['node_name']}** (`{log['event_type']}`) | "
                f"`{log['payload']}`"
            )


if __name__ == "__main__":
    render_app()
