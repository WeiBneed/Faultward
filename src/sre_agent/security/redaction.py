"""Deterministic sensitive-data redaction for logs and container environments."""

from __future__ import annotations

import re
from collections.abc import Mapping

REDACTED = "***REDACTED***"

_SENSITIVE_ENV_KEY_MARKERS = (
    "PASSWORD",
    "PASSWD",
    "SECRET",
    "TOKEN",
    "API_KEY",
    "ACCESS_KEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "AUTH",
)

# 1. Connection URI credentials: postgres://user:pass@host or redis://:pass@host
_URI_CRED_RE = re.compile(
    r"(?i)\b((?:postgres(?:ql)?|redis|rediss|mysql|amqp)://[^:/@\s]*:)([^@\s]+)(@)"
)

# 2. Authorization Bearer tokens
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9\-._~+/]+=*)")

# 3. Key-value secrets in logs: PASSWORD=..., api_key: "...", token='...'
_KV_SECRET_RE = re.compile(
    r"(?i)(\b[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY|PRIVATE_KEY)\b\s*[:=]\s*['\"]?)([^\s'\",;}\]]+)(['\"]?)"
)


def redact_text(text: str) -> str:
    """Mask passwords, tokens, keys, Bearer credentials, and DB URI secrets in text."""
    if not text:
        return text
    masked = _URI_CRED_RE.sub(rf"\1{REDACTED}\3", text)
    masked = _BEARER_RE.sub(rf"\1{REDACTED}", masked)
    masked = _KV_SECRET_RE.sub(rf"\1{REDACTED}\3", masked)
    return masked


def redact_env_dict(env: Mapping[str, str]) -> dict[str, str]:
    """Redact sensitive environment variable values while keeping safe config visible."""
    sanitized: dict[str, str] = {}
    for key, value in env.items():
        upper_key = key.upper()
        if any(marker in upper_key for marker in _SENSITIVE_ENV_KEY_MARKERS):
            sanitized[key] = REDACTED
        else:
            sanitized[key] = redact_text(str(value))
    return sanitized
