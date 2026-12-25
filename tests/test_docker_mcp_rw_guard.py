"""docker-ops-mcp-rw 安全护栏（白名单、前缀、原子防重放与冷却锁）单元测试与集成测试。"""

from __future__ import annotations

import asyncio
import secrets
import sys

import psycopg
import pytest

from mcp_servers.docker_ops_mcp.guard import (
    GuardError,
    validate_redis_prefix,
    validate_write_target,
    verify_and_consume_ticket_in_db,
)
from sre_agent.db.migrate import run_migrations
from sre_agent.db.pool import resolve_agent_db_dsn
from sre_agent.security.tickets import sign_ticket

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

TEST_HMAC_SECRET = "rw-guard-test-secret-001"


def test_target_whitelist_blocks_protected_infra() -> None:
    assert validate_write_target("order-service") == "order-service"
    for forbidden in ("agent-db", "sre-agent", "prometheus", "loki", "unknown-svc"):
        with pytest.raises(GuardError) as exc_info:
            validate_write_target(forbidden)
        assert exc_info.value.code == "ERR_FORBIDDEN_TARGET"


def test_redis_prefix_guard_blocks_empty_and_wildcards() -> None:
    assert validate_redis_prefix("test_bloat:") == "test_bloat:"
    for bad in ("", "   ", "*", "test_bloat:*", "user_session:"):
        with pytest.raises(GuardError) as exc_info:
            validate_redis_prefix(bad)
        assert exc_info.value.code == "ERR_INVALID_PREFIX"


async def test_atomic_replay_prevention_cooldown_and_compensate_bypass() -> None:
    await run_migrations()
    dsn = resolve_agent_db_dsn()
    inc_id = f"inc_guard_{secrets.token_hex(4)}"
    service = "order-service"

    # 准备测试工单、两张 execute 票据与一张 compensate 票据
    tkt_exec_1 = sign_ticket(
        secret=TEST_HMAC_SECRET,
        incident_id=inc_id,
        action_type="rollback_service",
        target_service=service,
        params={"name": service, "target_version": "v1-stable"},
        approver="oncall-sre",
        ticket_purpose="execute",
    )
    tkt_exec_2 = sign_ticket(
        secret=TEST_HMAC_SECRET,
        incident_id=inc_id,
        action_type="restart_container",
        target_service=service,
        params={"name": service},
        approver="oncall-sre",
        ticket_purpose="execute",
    )
    tkt_comp = sign_ticket(
        secret=TEST_HMAC_SECRET,
        incident_id=inc_id,
        action_type="rollback_service",
        target_service=service,
        params={"name": service, "target_version": "previous"},
        approver="oncall-sre",
        ticket_purpose="compensate",
    )

    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM service_cooldowns WHERE target_service = %s", (service,))
            await cur.execute(
                """
                INSERT INTO incidents (incident_id, status, severity, earliest_alert_starts_at)
                VALUES (%s, 'executing', 'critical', NOW())
                """,
                (inc_id,),
            )
            for tkt in (tkt_exec_1, tkt_exec_2, tkt_comp):
                await cur.execute(
                    """
                    INSERT INTO approval_tickets (
                        ticket_id, incident_id, ticket_purpose, action_type,
                        target_service, params_hash, approver, expires_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        tkt.ticket_id,
                        tkt.incident_id,
                        tkt.ticket_purpose,
                        tkt.action_type,
                        tkt.target_service,
                        tkt.params_hash,
                        tkt.approver,
                        tkt.expires_at,
                    ),
                )

    try:
        # 1. 第 1 张 execute 票据成功消费并上 10 分钟冷却锁
        consumed = await verify_and_consume_ticket_in_db(
            ticket=tkt_exec_1,
            expected_action_type="rollback_service",
            expected_target_service=service,
            expected_params={"name": service, "target_version": "v1-stable"},
            hmac_secret=TEST_HMAC_SECRET,
        )
        assert consumed.ticket_id == tkt_exec_1.ticket_id

        # 2. 重放同一张票据被拦截 (ERR_TICKET_REPLAY)
        with pytest.raises(GuardError) as replay_err:
            await verify_and_consume_ticket_in_db(
                ticket=tkt_exec_1,
                expected_action_type="rollback_service",
                expected_target_service=service,
                expected_params={"name": service, "target_version": "v1-stable"},
                hmac_secret=TEST_HMAC_SECRET,
            )
        assert replay_err.value.code == "ERR_TICKET_REPLAY"

        # 3. 冷却期内第 2 张 execute 票据被拦截 (ERR_COOLDOWN_ACTIVE)
        with pytest.raises(GuardError) as cooldown_err:
            await verify_and_consume_ticket_in_db(
                ticket=tkt_exec_2,
                expected_action_type="restart_container",
                expected_target_service=service,
                expected_params={"name": service},
                hmac_secret=TEST_HMAC_SECRET,
            )
        assert cooldown_err.value.code == "ERR_COOLDOWN_ACTIVE"

        # 4. 服务端验签的 compensate 补偿票据允许跳过冷却锁并成功消费
        comp_consumed = await verify_and_consume_ticket_in_db(
            ticket=tkt_comp,
            expected_action_type="rollback_service",
            expected_target_service=service,
            expected_params={"name": service, "target_version": "previous"},
            hmac_secret=TEST_HMAC_SECRET,
        )
        assert comp_consumed.ticket_purpose == "compensate"
    finally:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
                await cur.execute("DELETE FROM incidents WHERE incident_id = %s", (inc_id,))
                await cur.execute("DELETE FROM service_cooldowns WHERE target_service = %s", (service,))
