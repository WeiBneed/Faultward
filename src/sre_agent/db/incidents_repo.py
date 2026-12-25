"""agent-db 故障工单仓储层：双状态同步、2m 风暴聚合、幂等恢复与原子 CAS 审批事务。"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg_pool import AsyncConnectionPool

from sre_agent.graph.state import SEVERITY_RANK, IncidentState
from sre_agent.security.tickets import (
    ActionType,
    ApprovalTicket,
    sign_ticket,
)


class IncidentRepoError(RuntimeError):
    """工单仓储层基础异常。"""


class CooldownActiveError(IncidentRepoError):
    """目标服务仍处于 10 分钟写操作冷却锁中（对应 HTTP 429）。"""

    def __init__(self, target_service: str, cooldown_until: datetime) -> None:
        self.target_service = target_service
        self.cooldown_until = cooldown_until
        super().__init__(
            f"Service '{target_service}' is in cooldown until {cooldown_until.isoformat()}"
        )


class InvalidIncidentStateError(IncidentRepoError):
    """工单不存在、状态非 awaiting_approval 或已过期（对应 HTTP 409）。"""


def compute_alert_dedup_key(fingerprint: str, starts_at_iso: str) -> str:
    """计算单告警实例幂等键：sha256(fingerprint + ':' + starts_at_iso)。"""
    raw = f"{fingerprint}:{starts_at_iso}".encode()
    return hashlib.sha256(raw).hexdigest()


def _generate_incident_id(now: datetime | None = None) -> str:
    ts = (now or datetime.now(UTC)).strftime("%Y%m%d")
    return f"inc_{ts}_{secrets.token_hex(3)}"


def _normalize_severity(raw: str | None) -> str:
    val = (raw or "warning").lower()
    if val in SEVERITY_RANK:
        return val
    return "warning"


def _higher_severity(left: str, right: str) -> str:
    return left if SEVERITY_RANK.get(left, 0) >= SEVERITY_RANK.get(right, 0) else right


def _serialize_model_list(items: list[Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in items:
        if hasattr(item, "model_dump"):
            result.append(item.model_dump(mode="json"))
        elif isinstance(item, dict):
            result.append(item)
    return result


class IncidentRepository:
    """封装 agent-db 五张核心业务表的异步读写与原子事务操作。"""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def ingest_firing_alert(
        self,
        *,
        fingerprint: str,
        starts_at_iso: str,
        service: str,
        severity: str,
        alert_summary: dict[str, Any],
    ) -> dict[str, Any]:
        """接入 firing 告警：执行单告警去重 + 2 分钟早期活跃窗口风暴聚合。

        返回：{"action": "created" | "merged" | "deduplicated", "incident_id": str}
        """
        dedup_key = compute_alert_dedup_key(fingerprint, starts_at_iso)
        norm_severity = _normalize_severity(severity)
        starts_dt = datetime.fromisoformat(starts_at_iso.replace("Z", "+00:00"))

        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                # 1. 检查单告警实例幂等键
                await cur.execute(
                    "SELECT incident_id FROM alert_dedup WHERE dedup_key = %s",
                    (dedup_key,),
                )
                existing_dedup = await cur.fetchone()
                if existing_dedup is not None:
                    await conn.commit()
                    return {"action": "deduplicated", "incident_id": existing_dedup[0]}

                # 2. 查找 2 分钟内处于早期诊断态（triaging / investigating）的活跃工单并加行锁
                await cur.execute(
                    """
                    SELECT incident_id, severity, earliest_alert_starts_at,
                           affected_services, alert_fingerprints, alert_payloads
                    FROM incidents
                    WHERE status IN ('triaging', 'investigating')
                      AND created_at >= NOW() - INTERVAL '2 minutes'
                    ORDER BY created_at ASC
                    LIMIT 1
                    FOR UPDATE
                    """
                )
                active_row = await cur.fetchone()

                if active_row is not None:
                    (
                        incident_id,
                        cur_severity,
                        cur_earliest,
                        cur_services,
                        cur_fps,
                        cur_payloads,
                    ) = active_row

                    merged_severity = _higher_severity(cur_severity, norm_severity)
                    merged_earliest = min(cur_earliest, starts_dt)
                    merged_services = list(dict.fromkeys([*(cur_services or []), service]))
                    merged_fps = list(dict.fromkeys([*(cur_fps or []), fingerprint]))
                    merged_payloads = [*(cur_payloads or []), alert_summary]

                    await cur.execute(
                        """
                        UPDATE incidents
                        SET severity                 = %s,
                            earliest_alert_starts_at = %s,
                            active_firing_count      = active_firing_count + 1,
                            alerts_resolved_at       = NULL,
                            affected_services        = %s::jsonb,
                            alert_fingerprints       = %s::jsonb,
                            alert_payloads           = %s::jsonb,
                            updated_at               = NOW()
                        WHERE incident_id = %s
                        """,
                        (
                            merged_severity,
                            merged_earliest,
                            json.dumps(merged_services, ensure_ascii=False),
                            json.dumps(merged_fps, ensure_ascii=False),
                            json.dumps(merged_payloads, ensure_ascii=False),
                            incident_id,
                        ),
                    )
                    await cur.execute(
                        """
                        INSERT INTO alert_dedup (dedup_key, fingerprint, incident_id, last_status)
                        VALUES (%s, %s, %s, 'firing')
                        """,
                        (dedup_key, fingerprint, incident_id),
                    )
                    await self._insert_audit_log(
                        cur,
                        incident_id=incident_id,
                        node_name="WebhookAPI",
                        event_type="webhook",
                        payload={"action": "merged", "fingerprint": fingerprint, "service": service},
                    )
                    await conn.commit()
                    return {"action": "merged", "incident_id": incident_id}

                # 3. 未命中活跃早期工单，创建全新工单
                incident_id = _generate_incident_id()
                await cur.execute(
                    """
                    INSERT INTO incidents (
                        incident_id, status, severity, earliest_alert_starts_at,
                        active_firing_count, affected_services, alert_fingerprints, alert_payloads
                    ) VALUES (
                        %s, 'triaging', %s, %s, 1, %s::jsonb, %s::jsonb, %s::jsonb
                    )
                    """,
                    (
                        incident_id,
                        norm_severity,
                        starts_dt,
                        json.dumps([service], ensure_ascii=False),
                        json.dumps([fingerprint], ensure_ascii=False),
                        json.dumps([alert_summary], ensure_ascii=False),
                    ),
                )
                await cur.execute(
                    """
                    INSERT INTO alert_dedup (dedup_key, fingerprint, incident_id, last_status)
                    VALUES (%s, %s, %s, 'firing')
                    """,
                    (dedup_key, fingerprint, incident_id),
                )
                await self._insert_audit_log(
                    cur,
                    incident_id=incident_id,
                    node_name="WebhookAPI",
                    event_type="webhook",
                    payload={"action": "created", "fingerprint": fingerprint, "service": service},
                )
                await conn.commit()
                return {"action": "created", "incident_id": incident_id}
            except Exception:
                await conn.rollback()
                raise

    async def ingest_resolved_alert(
        self,
        *,
        fingerprint: str,
        starts_at_iso: str,
    ) -> dict[str, Any]:
        """处理 Alertmanager 推送的 resolved 事件：幂等扣减 active_firing_count。"""
        dedup_key = compute_alert_dedup_key(fingerprint, starts_at_iso)

        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    """
                    UPDATE alert_dedup
                    SET last_status = 'resolved', updated_at = NOW()
                    WHERE dedup_key = %s AND last_status = 'firing'
                    RETURNING incident_id
                    """,
                    (dedup_key,),
                )
                row = await cur.fetchone()
                if row is None:
                    await conn.commit()
                    return {"action": "ignored", "incident_id": None}

                incident_id = row[0]
                await cur.execute(
                    """
                    UPDATE incidents
                    SET active_firing_count = GREATEST(active_firing_count - 1, 0),
                        alerts_resolved_at  = CASE
                            WHEN active_firing_count - 1 <= 0 THEN NOW()
                            ELSE alerts_resolved_at
                        END,
                        updated_at          = NOW()
                    WHERE incident_id = %s
                    RETURNING active_firing_count, alerts_resolved_at
                    """,
                    (incident_id,),
                )
                updated = await cur.fetchone()
                await self._insert_audit_log(
                    cur,
                    incident_id=incident_id,
                    node_name="WebhookAPI",
                    event_type="webhook",
                    payload={
                        "action": "resolved_alert",
                        "fingerprint": fingerprint,
                        "remaining_firing": updated[0] if updated else 0,
                    },
                )
                await conn.commit()
                return {
                    "action": "resolved_decremented",
                    "incident_id": incident_id,
                    "active_firing_count": updated[0] if updated else 0,
                }
            except Exception:
                await conn.rollback()
                raise

    async def sync_from_state(
        self,
        state: IncidentState,
        *,
        node_name: str,
        event_type: str,
        audit_payload: dict[str, Any] | None = None,
        latency_ms: int = 0,
        expires_at: datetime | None = None,
        total_tokens_delta: int = 0,
        cost_usd_delta: float = 0.0,
    ) -> None:
        """双状态同步协议：将 LangGraph State 同步落库至 incidents 表并追加审计日志。"""
        incident_id = state["incident_id"]
        evidence_json = json.dumps(
            _serialize_model_list(list(state.get("evidence", []))),
            ensure_ascii=False,
        )
        hypotheses_json = json.dumps(
            _serialize_model_list(list(state.get("hypotheses", []))),
            ensure_ascii=False,
        )
        plan = state.get("remediation_plan")
        plan_json = (
            json.dumps(
                plan.model_dump(mode="json") if hasattr(plan, "model_dump") else plan,
                ensure_ascii=False,
            )
            if plan is not None
            else None
        )
        services_json = json.dumps(list(state.get("affected_services", [])), ensure_ascii=False)

        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    """
                    UPDATE incidents
                    SET status            = %s,
                        affected_services = %s::jsonb,
                        evidence          = %s::jsonb,
                        hypotheses        = %s::jsonb,
                        remediation_plan  = %s::jsonb,
                        total_tokens      = total_tokens + %s,
                        cost_usd          = cost_usd + %s,
                        expires_at        = COALESCE(%s, expires_at),
                        updated_at        = NOW()
                    WHERE incident_id = %s
                    """,
                    (
                        state["status"],
                        services_json,
                        evidence_json,
                        hypotheses_json,
                        plan_json,
                        total_tokens_delta,
                        cost_usd_delta,
                        expires_at,
                        incident_id,
                    ),
                )
                await self._insert_audit_log(
                    cur,
                    incident_id=incident_id,
                    node_name=node_name,
                    event_type=event_type,
                    payload=audit_payload or {"status": state["status"]},
                    latency_ms=latency_ms,
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def approve_incident_atomic(
        self,
        *,
        incident_id: str,
        approver: str,
        ticket_secret: str,
        action_type: ActionType,
        target_service: str,
        params: dict[str, Any],
        is_compensatable: bool = False,
        compensate_params: dict[str, Any] | None = None,
        comment: str = "",
        ticket_ttl_minutes: int = 10,
    ) -> tuple[ApprovalTicket, ApprovalTicket | None]:
        """审批通过同步原子 CAS 抢锁事务：冷却检查 -> CAS 状态切换 -> 签发并落库票据。"""
        now = datetime.now(UTC)
        execute_ticket = sign_ticket(
            secret=ticket_secret,
            incident_id=incident_id,
            action_type=action_type,
            target_service=target_service,
            params=params,
            approver=approver,
            ticket_purpose="execute",
            ttl_minutes=ticket_ttl_minutes,
            now=now,
        )
        compensate_ticket: ApprovalTicket | None = None
        if is_compensatable and compensate_params is not None:
            compensate_ticket = sign_ticket(
                secret=ticket_secret,
                incident_id=incident_id,
                action_type=action_type,
                target_service=target_service,
                params=compensate_params,
                approver=approver,
                ticket_purpose="compensate",
                ttl_minutes=ticket_ttl_minutes,
                now=now,
            )

        expires_dt = now + timedelta(minutes=ticket_ttl_minutes)

        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                # 1. 检查 10 分钟服务冷却锁
                await cur.execute(
                    """
                    SELECT cooldown_until
                    FROM service_cooldowns
                    WHERE target_service = %s AND cooldown_until > NOW()
                    """,
                    (target_service,),
                )
                cooldown_row = await cur.fetchone()
                if cooldown_row is not None:
                    await conn.rollback()
                    raise CooldownActiveError(target_service, cooldown_row[0])

                # 2. 原子 CAS 抢锁：awaiting_approval -> executing
                await cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'executing', updated_at = NOW()
                    WHERE incident_id = %s
                      AND status = 'awaiting_approval'
                      AND (expires_at IS NULL OR expires_at > NOW())
                    RETURNING incident_id
                    """,
                    (incident_id,),
                )
                cas_row = await cur.fetchone()
                if cas_row is None:
                    await conn.rollback()
                    raise InvalidIncidentStateError(
                        f"Incident '{incident_id}' is not in valid awaiting_approval state"
                    )

                # 3. 写入一次性执行票据
                await cur.execute(
                    """
                    INSERT INTO approval_tickets (
                        ticket_id, incident_id, ticket_purpose, action_type,
                        target_service, params_hash, approver, expires_at
                    ) VALUES (%s, %s, 'execute', %s, %s, %s, %s, %s)
                    """,
                    (
                        execute_ticket.ticket_id,
                        incident_id,
                        action_type,
                        target_service,
                        execute_ticket.params_hash,
                        approver,
                        expires_dt,
                    ),
                )

                # 4. 若动作支持补偿，同事务追加写入 compensate 备用票据
                if compensate_ticket is not None:
                    await cur.execute(
                        """
                        INSERT INTO approval_tickets (
                            ticket_id, incident_id, ticket_purpose, action_type,
                            target_service, params_hash, approver, expires_at
                        ) VALUES (%s, %s, 'compensate', %s, %s, %s, %s, %s)
                        """,
                        (
                            compensate_ticket.ticket_id,
                            incident_id,
                            action_type,
                            target_service,
                            compensate_ticket.params_hash,
                            approver,
                            expires_dt,
                        ),
                    )

                await self._insert_audit_log(
                    cur,
                    incident_id=incident_id,
                    node_name="ApprovalAPI",
                    event_type="approval",
                    payload={
                        "decision": "approved",
                        "approver": approver,
                        "comment": comment,
                        "execute_ticket_id": execute_ticket.ticket_id,
                        "compensate_ticket_id": (
                            compensate_ticket.ticket_id if compensate_ticket else None
                        ),
                    },
                )
                await conn.commit()
                return execute_ticket, compensate_ticket
            except Exception:
                await conn.rollback()
                raise

    async def reject_incident_atomic(
        self,
        *,
        incident_id: str,
        approver: str,
        comment: str = "",
    ) -> None:
        """审批拒绝同步原子 CAS：awaiting_approval -> rejected。"""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'rejected', updated_at = NOW()
                    WHERE incident_id = %s
                      AND status = 'awaiting_approval'
                    RETURNING incident_id
                    """,
                    (incident_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    await conn.rollback()
                    raise InvalidIncidentStateError(
                        f"Incident '{incident_id}' is not in awaiting_approval state"
                    )
                await self._insert_audit_log(
                    cur,
                    incident_id=incident_id,
                    node_name="ApprovalAPI",
                    event_type="approval",
                    payload={"decision": "rejected", "approver": approver, "comment": comment},
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def reap_expired_approvals(self) -> list[str]:
        """回收已过期的 awaiting_approval 工单，原子置为 escalated 并记录审计日志。"""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            try:
                await cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'escalated', updated_at = NOW()
                    WHERE status = 'awaiting_approval' AND expires_at < NOW()
                    RETURNING incident_id
                    """
                )
                rows = await cur.fetchall()
                expired_ids = [r[0] for r in rows]
                for inc_id in expired_ids:
                    await self._insert_audit_log(
                        cur,
                        incident_id=inc_id,
                        node_name="LifecycleReaper",
                        event_type="recovery",
                        payload={"reason": "approval_expired"},
                    )
                await conn.commit()
                return expired_ids
            except Exception:
                await conn.rollback()
                raise

    async def is_service_in_cooldown(self, target_service: str) -> datetime | None:
        """检查服务是否处于 10 分钟写操作冷却期，若在冷却期返回 cooldown_until。"""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT cooldown_until
                FROM service_cooldowns
                WHERE target_service = %s AND cooldown_until > NOW()
                """,
                (target_service,),
            )
            row = await cur.fetchone()
            return row[0] if row is not None else None

    async def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        """按 incident_id 查询工单完整记录。"""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT incident_id, status, severity, earliest_alert_starts_at,
                       active_firing_count, alerts_resolved_at, affected_services,
                       alert_fingerprints, alert_payloads, evidence, hypotheses,
                       remediation_plan, total_tokens, cost_usd, expires_at,
                       created_at, updated_at
                FROM incidents
                WHERE incident_id = %s
                """,
                (incident_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return {
                "incident_id": row[0],
                "status": row[1],
                "severity": row[2],
                "earliest_alert_starts_at": row[3],
                "active_firing_count": row[4],
                "alerts_resolved_at": row[5],
                "affected_services": row[6],
                "alert_fingerprints": row[7],
                "alert_payloads": row[8],
                "evidence": row[9],
                "hypotheses": row[10],
                "remediation_plan": row[11],
                "total_tokens": row[12],
                "cost_usd": float(row[13]),
                "expires_at": row[14],
                "created_at": row[15],
                "updated_at": row[16],
            }

    async def list_incidents(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按创建时间倒序分页查询工单列表。"""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            if status:
                await cur.execute(
                    """
                    SELECT incident_id, status, severity, affected_services,
                           active_firing_count, total_tokens, cost_usd,
                           expires_at, created_at, updated_at
                    FROM incidents
                    WHERE status = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (status, limit),
                )
            else:
                await cur.execute(
                    """
                    SELECT incident_id, status, severity, affected_services,
                           active_firing_count, total_tokens, cost_usd,
                           expires_at, created_at, updated_at
                    FROM incidents
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (limit,),
                )
            rows = await cur.fetchall()
            return [
                {
                    "incident_id": r[0],
                    "status": r[1],
                    "severity": r[2],
                    "affected_services": r[3],
                    "active_firing_count": r[4],
                    "total_tokens": r[5],
                    "cost_usd": float(r[6]),
                    "expires_at": r[7],
                    "created_at": r[8],
                    "updated_at": r[9],
                }
                for r in rows
            ]

    async def get_audit_logs(self, incident_id: str) -> list[dict[str, Any]]:
        """按时间正序查询指定工单的完整操作审计日志。"""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT id, incident_id, node_name, event_type, payload, latency_ms, created_at
                FROM audit_logs
                WHERE incident_id = %s
                ORDER BY created_at ASC, id ASC
                """,
                (incident_id,),
            )
            rows = await cur.fetchall()
            return [
                {
                    "id": r[0],
                    "incident_id": r[1],
                    "node_name": r[2],
                    "event_type": r[3],
                    "payload": r[4],
                    "latency_ms": r[5],
                    "created_at": r[6],
                }
                for r in rows
            ]

    @staticmethod
    async def _insert_audit_log(
        cur: Any,
        *,
        incident_id: str,
        node_name: str,
        event_type: str,
        payload: dict[str, Any],
        latency_ms: int = 0,
    ) -> None:
        await cur.execute(
            """
            INSERT INTO audit_logs (incident_id, node_name, event_type, payload, latency_ms)
            VALUES (%s, %s, %s, %s::jsonb, %s)
            """,
            (
                incident_id,
                node_name,
                event_type,
                json.dumps(payload, ensure_ascii=False),
                latency_ms,
            ),
        )
