"""Integration tests for agent-db schema migration and CHECK constraints."""

from __future__ import annotations

import asyncio
import sys

import psycopg
import pytest

from sre_agent.db.migrate import run_migrations
from sre_agent.db.pool import check_db_health, open_async_pool

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

EXPECTED_TABLES = {
    "incidents",
    "alert_dedup",
    "approval_tickets",
    "service_cooldowns",
    "audit_logs",
}


async def test_migrations_idempotent_and_tables_exist() -> None:
    applied_first = await run_migrations()
    applied_second = await run_migrations()
    assert "001_init_agent_db.sql" in applied_first
    assert applied_first == applied_second

    async with open_async_pool() as pool:
        assert await check_db_health(pool) is True
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'public'
                """
            )
            rows = await cur.fetchall()
            existing_tables = {row[0] for row in rows}

    assert EXPECTED_TABLES.issubset(existing_tables)


async def test_incidents_status_check_constraint_enforced() -> None:
    await run_migrations()
    async with open_async_pool() as pool, pool.connection() as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.CheckViolation):
            await cur.execute(
                """
                INSERT INTO incidents (
                    incident_id, status, severity, earliest_alert_starts_at
                ) VALUES (
                    'inc_test_invalid_status', 'non_existent_status', 'critical', NOW()
                )
                """
            )
        await conn.rollback()


async def test_approval_tickets_purpose_check_constraint_enforced() -> None:
    await run_migrations()
    async with open_async_pool() as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO incidents (
                incident_id, status, severity, earliest_alert_starts_at
            ) VALUES (
                'inc_test_ticket_check', 'awaiting_approval', 'warning', NOW()
            )
            ON CONFLICT (incident_id) DO NOTHING
            """
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            await cur.execute(
                """
                INSERT INTO approval_tickets (
                    ticket_id, incident_id, ticket_purpose, action_type,
                    target_service, params_hash, approver, expires_at
                ) VALUES (
                    'tkt_invalid_purpose', 'inc_test_ticket_check', 'bypass',
                    'restart_container', 'order-service', 'abc', 'tester',
                    NOW() + INTERVAL '10 minutes'
                )
                """
            )
        await conn.rollback()
