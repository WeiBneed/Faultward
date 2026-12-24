"""Unit tests for sensitive data redaction and HMAC approval ticket verification."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sre_agent.security.redaction import REDACTED, redact_env_dict, redact_text
from sre_agent.security.tickets import (
    TicketVerificationError,
    sign_ticket,
    verify_ticket,
)

TEST_SECRET = "unit-test-hmac-secret-999"


def test_redact_text_masks_uri_bearer_and_kv_secrets() -> None:
    raw = (
        "Failed connecting to postgresql://faultward:s3cr3tPass@app-postgres:5432/orders "
        "with Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc "
        "API_KEY=sk-live-123456 password=my_pw"
    )
    cleaned = redact_text(raw)
    assert "s3cr3tPass" not in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "sk-live-123456" not in cleaned
    assert "my_pw" not in cleaned
    assert f"postgresql://faultward:{REDACTED}@app-postgres:5432/orders" in cleaned
    assert f"Bearer {REDACTED}" in cleaned


def test_redact_env_dict_masks_sensitive_keys_and_db_urls() -> None:
    env = {
        "APP_VERSION": "v2-buggy",
        "DATABASE_URL": "postgresql://app:topsecret@app-postgres:5432/orders",
        "OPENAI_API_KEY": "sk-proj-xyz",
        "MCP_RW_TOKEN": "rw-secret",
    }
    cleaned = redact_env_dict(env)
    assert cleaned["APP_VERSION"] == "v2-buggy"
    assert cleaned["DATABASE_URL"] == f"postgresql://app:{REDACTED}@app-postgres:5432/orders"
    assert cleaned["OPENAI_API_KEY"] == REDACTED
    assert cleaned["MCP_RW_TOKEN"] == REDACTED


def test_sign_and_verify_execute_and_compensate_tickets() -> None:
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    exec_ticket = sign_ticket(
        secret=TEST_SECRET,
        incident_id="inc_001",
        action_type="rollback_service",
        target_service="order-service",
        params={"name": "order-service", "target_version": "v1-stable", "dry_run": True},
        approver="oncall-sre",
        ticket_purpose="execute",
        ttl_minutes=10,
        now=now,
    )
    verified = verify_ticket(
        exec_ticket,
        secret=TEST_SECRET,
        expected_action_type="rollback_service",
        expected_target_service="order-service",
        expected_params={"name": "order-service", "target_version": "v1-stable"},
        now=now + timedelta(minutes=5),
    )
    assert verified.ticket_purpose == "execute"

    comp_ticket = sign_ticket(
        secret=TEST_SECRET,
        incident_id="inc_001",
        action_type="rollback_service",
        target_service="order-service",
        params={"name": "order-service", "target_version": "previous"},
        approver="oncall-sre",
        ticket_purpose="compensate",
        ttl_minutes=10,
        now=now,
    )
    verified_comp = verify_ticket(
        comp_ticket,
        secret=TEST_SECRET,
        expected_action_type="rollback_service",
        expected_target_service="order-service",
        expected_params={"name": "order-service", "target_version": "previous"},
        now=now + timedelta(minutes=2),
    )
    assert verified_comp.ticket_purpose == "compensate"


def test_verify_ticket_rejects_tampered_purpose_or_params() -> None:
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    ticket = sign_ticket(
        secret=TEST_SECRET,
        incident_id="inc_002",
        action_type="rollback_service",
        target_service="order-service",
        params={"name": "order-service", "target_version": "v1-stable"},
        approver="oncall-sre",
        ticket_purpose="execute",
        now=now,
    )

    tampered = ticket.model_copy(update={"ticket_purpose": "compensate"})
    with pytest.raises(TicketVerificationError, match="signature invalid"):
        verify_ticket(
            tampered,
            secret=TEST_SECRET,
            expected_action_type="rollback_service",
            expected_target_service="order-service",
            expected_params={"name": "order-service", "target_version": "v1-stable"},
            now=now + timedelta(minutes=1),
        )

    with pytest.raises(TicketVerificationError, match="params_hash mismatch"):
        verify_ticket(
            ticket,
            secret=TEST_SECRET,
            expected_action_type="rollback_service",
            expected_target_service="order-service",
            expected_params={"name": "order-service", "target_version": "v2-buggy"},
            now=now + timedelta(minutes=1),
        )


def test_verify_ticket_rejects_expired_and_empty_secret() -> None:
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    ticket = sign_ticket(
        secret=TEST_SECRET,
        incident_id="inc_003",
        action_type="restart_container",
        target_service="order-service",
        params={"name": "order-service"},
        approver="oncall-sre",
        ttl_minutes=10,
        now=now,
    )

    with pytest.raises(TicketVerificationError, match="expired"):
        verify_ticket(
            ticket,
            secret=TEST_SECRET,
            expected_action_type="restart_container",
            expected_target_service="order-service",
            expected_params={"name": "order-service"},
            now=now + timedelta(minutes=10, seconds=1),
        )

    with pytest.raises(TicketVerificationError, match="Fail-Closed"):
        verify_ticket(
            ticket,
            secret="",
            expected_action_type="restart_container",
            expected_target_service="order-service",
            expected_params={"name": "order-service"},
            now=now + timedelta(minutes=1),
        )
