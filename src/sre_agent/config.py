"""Centralized Fail-Closed configuration loaded via pydantic-settings."""

from __future__ import annotations

from functools import lru_cache
from typing import Final

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROTECTED_INFRA_TARGETS: Final[frozenset[str]] = frozenset(
    {
        "agent-db",
        "sre-agent",
        "streamlit-ui",
        "prometheus",
        "alertmanager",
        "loki",
        "promtail",
        "tempo",
        "prometheus-mcp",
        "loki-mcp",
        "tempo-mcp",
        "docker-ops-mcp-ro",
        "docker-ops-mcp-rw",
    }
)

DEFAULT_ALLOWED_WRITE_TARGETS: Final[tuple[str, ...]] = (
    "api-gateway",
    "order-service",
    "payment-service",
    "app-postgres",
    "app-redis",
)


class FaultwardSettings(BaseSettings):
    """Fail-Closed application settings for Faultward control plane and tools."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Required Security Secrets (Fail-Closed) ---
    faultward_api_key: SecretStr = Field(..., description="Control plane X-API-Key")
    webhook_secret: SecretStr = Field(..., description="Alertmanager Bearer webhook secret")
    ticket_hmac_secret: SecretStr = Field(..., description="HMAC-SHA256 secret for approval tickets")
    mcp_ro_token: SecretStr = Field(..., description="Bearer token for RO MCP servers (:8101-:8104)")
    mcp_rw_token: SecretStr = Field(..., description="Bearer token for RW MCP server (:8105)")

    # --- Independent Agent Database ---
    agent_db_dsn: str = Field(
        default="postgresql://faultward:faultward@localhost:5433/agent_db",
        description="PostgreSQL DSN for isolated agent-db",
    )

    # --- LLM Configuration ---
    llm_api_key: SecretStr = Field(..., description="OpenAI-compatible LLM API key")
    llm_base_url: str = Field(default="https://api.openai.com/v1")
    fast_model: str = Field(default="gpt-4o-mini")
    main_model: str = Field(default="gpt-4o")
    llm_temperature: float = Field(default=0.0, ge=0.0, le=1.0)

    # --- 5 Independent streamable-http MCP Endpoints ---
    prometheus_mcp_url: str = Field(default="http://localhost:8101/mcp")
    loki_mcp_url: str = Field(default="http://localhost:8102/mcp")
    tempo_mcp_url: str = Field(default="http://localhost:8103/mcp")
    docker_ops_mcp_ro_url: str = Field(default="http://localhost:8104/mcp")
    docker_ops_mcp_rw_url: str = Field(default="http://localhost:8105/mcp")

    # --- Observability Backends ---
    prometheus_url: str = Field(default="http://localhost:9090")
    loki_url: str = Field(default="http://localhost:3100")
    tempo_url: str = Field(default="http://localhost:3200")

    # --- Runtime Budgets & Guardrails ---
    max_evidence_tokens: int = Field(default=4500, ge=500, le=16000)
    worker_timeout_seconds: int = Field(default=20, ge=5, le=120)
    worker_max_turns: int = Field(default=3, ge=1, le=6)
    approval_ttl_minutes: int = Field(default=15, ge=1, le=60)
    ticket_ttl_minutes: int = Field(default=10, ge=1, le=30)
    cooldown_minutes: int = Field(default=10, ge=1, le=60)

    # --- Write Target Whitelist ---
    allowed_write_targets: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_WRITE_TARGETS),
        description="Explicit whitelist of containers eligible for guarded write operations",
    )

    lab_fault_injection_enabled: bool = Field(default=False)

    @field_validator(
        "faultward_api_key",
        "webhook_secret",
        "ticket_hmac_secret",
        "mcp_ro_token",
        "mcp_rw_token",
        "llm_api_key",
    )
    @classmethod
    def _must_be_non_empty_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("Security secret must not be empty or whitespace")
        return value

    @field_validator("allowed_write_targets")
    @classmethod
    def _reject_protected_targets(cls, targets: list[str]) -> list[str]:
        normalized = [t.strip() for t in targets if t.strip()]
        forbidden = sorted(set(normalized) & PROTECTED_INFRA_TARGETS)
        if forbidden:
            raise ValueError(
                f"Protected control-plane/observability targets cannot be in allowed_write_targets: {forbidden}"
            )
        return normalized

    @model_validator(mode="after")
    def _enforce_distinct_mcp_tokens(self) -> FaultwardSettings:
        if self.mcp_ro_token.get_secret_value() == self.mcp_rw_token.get_secret_value():
            raise ValueError("MCP_RO_TOKEN and MCP_RW_TOKEN must be distinct for RBAC hard isolation")
        return self


@lru_cache(maxsize=1)
def get_settings() -> FaultwardSettings:
    """Return cached singleton settings instance."""
    return FaultwardSettings()
