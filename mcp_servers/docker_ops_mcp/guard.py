"""docker-ops-mcp-rw 受控写安全护栏：白名单、前缀校验、HMAC 验签与 agent-db 原子防重放/冷却锁。"""

from __future__ import annotations

import os
from typing import Any

import psycopg

from sre_agent.config import DEFAULT_ALLOWED_WRITE_TARGETS, PROTECTED_INFRA_TARGETS
from sre_agent.db.pool import resolve_agent_db_dsn
from sre_agent.security.tickets import ApprovalTicket, TicketVerificationError, verify_ticket

ALLOWED_REDIS_PREFIXES = ("test_bloat:", "cache:")


class GuardError(ValueError):
    """写操作安全护栏拦截异常（携带标准业务错误码）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def validate_write_target(
    target_service: str,
    *,
    allowed_targets: set[str] | None = None,
) -> str:
    """校验目标容器必须在白名单内，且严禁触碰 agent-db、sre-agent 及监控栈。"""
    clean = target_service.strip()
    if not clean or clean in PROTECTED_INFRA_TARGETS:
        raise GuardError(
            "ERR_FORBIDDEN_TARGET",
            f"禁止对受保护基础设施或控制面容器执行写操作: {clean!r}",
        )
    whitelist = allowed_targets if allowed_targets is not None else set(DEFAULT_ALLOWED_WRITE_TARGETS)
    if clean not in whitelist:
        raise GuardError(
            "ERR_FORBIDDEN_TARGET",
            f"目标容器不在允许写操作白名单内: {clean!r}",
        )
    return clean


def validate_redis_prefix(prefix: str) -> str:
    """强制校验 Redis 清理前缀非空、非通配符且命中安全前缀白名单。"""
    clean = prefix.strip()
    if not clean or clean == "*" or "*" in clean:
        raise GuardError("ERR_INVALID_PREFIX", f"禁止空前缀或通配符清理 Redis: {prefix!r}")
    if not any(clean.startswith(allowed) for allowed in ALLOWED_REDIS_PREFIXES):
        raise GuardError(
            "ERR_INVALID_PREFIX",
            f"Redis 前缀不在安全白名单 {ALLOWED_REDIS_PREFIXES} 内: {clean!r}",
        )
    return clean


async def verify_and_consume_ticket_in_db(
    *,
    ticket: ApprovalTicket | dict[str, Any],
    expected_action_type: str,
    expected_target_service: str,
    expected_params: dict[str, Any],
    dry_run: bool = False,
    hmac_secret: str | None = None,
    db_dsn: str | None = None,
    cooldown_minutes: int = 10,
) -> ApprovalTicket:
    """执行 HMAC 验签，并在非 dry_run 时于 agent-db 单一事务内完成原子防重放消费与冷却锁核验。"""
    secret = hmac_secret if hmac_secret is not None else os.getenv("TICKET_HMAC_SECRET", "")
    try:
        parsed = verify_ticket(
            ticket,
            secret=secret,
            expected_action_type=expected_action_type,
            expected_target_service=expected_target_service,
            expected_params=expected_params,
        )
    except TicketVerificationError as exc:
        raise GuardError("ERR_TICKET_REPLAY", str(exc)) from exc

    # dry_run 演练仅校验签名与参数，不消费数据库一次性票据，也不刷新冷却锁
    if dry_run:
        return parsed

    dsn = resolve_agent_db_dsn(db_dsn)
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=False) as conn:
        async with conn.cursor() as cur:
            # 1. 原子消费一次性票据（防重放、防篡改、防过期）
            await cur.execute(
                """
                UPDATE approval_tickets
                SET consumed_at = NOW()
                WHERE ticket_id = %s
                  AND incident_id = %s
                  AND ticket_purpose = %s
                  AND action_type = %s
                  AND target_service = %s
                  AND params_hash = %s
                  AND consumed_at IS NULL
                  AND expires_at > NOW()
                RETURNING ticket_purpose
                """,
                (
                    parsed.ticket_id,
                    parsed.incident_id,
                    parsed.ticket_purpose,
                    parsed.action_type,
                    parsed.target_service,
                    parsed.params_hash,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                await conn.rollback()
                raise GuardError(
                    "ERR_TICKET_REPLAY",
                    f"票据不存在、已消费或已过期: {parsed.ticket_id}",
                )

            db_purpose = str(row[0])

            # 2. 仅由数据库验签后的 ticket_purpose='compensate' 允许跳过冷却锁；
            #    正向 execute 执行单条条件原子 UPSERT 核验并刷新 10 分钟冷却锁（无首次插入竞态）
            if db_purpose == "execute":
                await cur.execute(
                    """
                    INSERT INTO service_cooldowns (
                        target_service, last_incident_id, last_action_type,
                        last_action_at, cooldown_until
                    ) VALUES (
                        %s, %s, %s, NOW(), NOW() + (%s * INTERVAL '1 minute')
                    )
                    ON CONFLICT (target_service) DO UPDATE
                    SET last_incident_id = EXCLUDED.last_incident_id,
                        last_action_type = EXCLUDED.last_action_type,
                        last_action_at   = EXCLUDED.last_action_at,
                        cooldown_until   = EXCLUDED.cooldown_until
                    WHERE service_cooldowns.cooldown_until <= NOW()
                    RETURNING target_service
                    """,
                    (
                        parsed.target_service,
                        parsed.incident_id,
                        parsed.action_type,
                        cooldown_minutes,
                    ),
                )
                lock_row = await cur.fetchone()
                if lock_row is None:
                    # 冷却锁有效：回滚整个事务（连带回滚票据消费）
                    await conn.rollback()
                    raise GuardError(
                        "ERR_COOLDOWN_ACTIVE",
                        f"目标服务 {parsed.target_service} 正处于 {cooldown_minutes} 分钟冷却保护期内",
                    )

        await conn.commit()

    return parsed
