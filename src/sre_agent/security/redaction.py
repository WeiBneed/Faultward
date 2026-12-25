"""日志与容器环境变量的确定性敏感信息脱敏引擎。"""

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

# 1. 数据库/中间件连接串凭据：postgres://user:pass@host 或 redis://:pass@host
_URI_CRED_RE = re.compile(
    r"(?i)\b((?:postgres(?:ql)?|redis|rediss|mysql|amqp)://[^:/@\s]*:)([^@\s]+)(@)"
)

# 2. HTTP Authorization Bearer 令牌
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9\-._~+/]+=*)")

# 3. 日志中的键值对密钥：PASSWORD=...、api_key: "..."、token='...'
_KV_SECRET_RE = re.compile(
    r"(?i)(\b[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY|PRIVATE_KEY)\b\s*[:=]\s*['\"]?)([^\s'\",;}\]]+)(['\"]?)"
)


def redact_text(text: str) -> str:
    """掩码文本中的密码、Token、API Key、Bearer 凭据与数据库连接串密钥。"""
    if not text:
        return text
    masked = _URI_CRED_RE.sub(rf"\1{REDACTED}\3", text)
    masked = _BEARER_RE.sub(rf"\1{REDACTED}", masked)
    masked = _KV_SECRET_RE.sub(rf"\1{REDACTED}\3", masked)
    return masked


def redact_env_dict(env: Mapping[str, str]) -> dict[str, str]:
    """脱敏环境变量字典中的敏感键值，同时保留非敏感运行配置（如 APP_VERSION）可见。"""
    sanitized: dict[str, str] = {}
    for key, value in env.items():
        upper_key = key.upper()
        if any(marker in upper_key for marker in _SENSITIVE_ENV_KEY_MARKERS):
            sanitized[key] = REDACTED
        else:
            sanitized[key] = redact_text(str(value))
    return sanitized
