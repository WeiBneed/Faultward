"""Unit tests for Fail-Closed FaultwardSettings configuration."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sre_agent.config import FaultwardSettings


def _valid_env() -> dict[str, str]:
    return {
        "FAULTWARD_API_KEY": "api-secret-001",
        "WEBHOOK_SECRET": "webhook-secret-001",
        "TICKET_HMAC_SECRET": "hmac-secret-001",
        "MCP_RO_TOKEN": "ro-token-001",
        "MCP_RW_TOKEN": "rw-token-001",
        "LLM_API_KEY": "llm-secret-001",
    }


def test_settings_loads_with_valid_required_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, val in _valid_env().items():
        monkeypatch.setenv(key, val)

    settings = FaultwardSettings(_env_file=None)
    assert settings.faultward_api_key.get_secret_value() == "api-secret-001"
    assert settings.max_evidence_tokens == 4500
    assert settings.cooldown_minutes == 10
    assert "agent-db" not in settings.allowed_write_targets
    assert "order-service" in settings.allowed_write_targets


def test_settings_fail_closed_when_required_secret_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _valid_env()
    env.pop("FAULTWARD_API_KEY")
    for key in _valid_env():
        monkeypatch.delenv(key, raising=False)
    for key, val in env.items():
        monkeypatch.setenv(key, val)

    with pytest.raises(ValidationError):
        FaultwardSettings(_env_file=None)


def test_settings_fail_closed_when_secret_is_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _valid_env()
    env["TICKET_HMAC_SECRET"] = "   "
    for key, val in env.items():
        monkeypatch.setenv(key, val)

    with pytest.raises(ValidationError, match="must not be empty"):
        FaultwardSettings(_env_file=None)


def test_settings_rejects_identical_ro_and_rw_mcp_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    env = _valid_env()
    env["MCP_RW_TOKEN"] = env["MCP_RO_TOKEN"]
    for key, val in env.items():
        monkeypatch.setenv(key, val)

    with pytest.raises(ValidationError, match="must be distinct"):
        FaultwardSettings(_env_file=None)


def test_settings_rejects_protected_infra_in_write_whitelist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key, val in _valid_env().items():
        monkeypatch.setenv(key, val)

    with pytest.raises(ValidationError, match="Protected control-plane"):
        FaultwardSettings(
            _env_file=None,
            allowed_write_targets=["order-service", "agent-db"],
        )
