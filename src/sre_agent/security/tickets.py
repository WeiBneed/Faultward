"""受控写操作的 HMAC-SHA256 一次性审批票据签发与 Fail-Closed 验签库。"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

TicketPurpose = Literal["execute", "compensate"]
ActionType = Literal[
    "restart_container",
    "start_container",
    "rollback_service",
    "flush_redis_prefix",
]

_CANONICAL_PARAM_KEYS: dict[str, tuple[str, ...]] = {
    "restart_container": ("name",),
    "start_container": ("name",),
    "rollback_service": ("name", "target_version"),
    "flush_redis_prefix": ("prefix",),
}


class TicketVerificationError(ValueError):
    """票据 HMAC 签名无效、已过期、用途/参数不匹配或密钥未配置时抛出。"""


class ApprovalTicket(BaseModel):
    """经 HMAC 签名的一次性写操作授权票据。"""

    ticket_id: str = Field(..., min_length=8)
    incident_id: str = Field(..., min_length=1)
    ticket_purpose: TicketPurpose = "execute"
    action_type: ActionType
    target_service: str = Field(..., min_length=1)
    params_hash: str = Field(..., min_length=64, max_length=64)
    approver: str = Field(..., min_length=1)
    expires_at: str = Field(..., description="ISO8601 UTC 过期时间戳")
    signature: str = Field(..., min_length=64, max_length=64)


def canonical_action_params(action_type: str, params: dict[str, Any]) -> dict[str, Any]:
    """提取动作的规范化参数字典，严格排除 ticket 与 dry_run 字段。"""
    allowed_keys = _CANONICAL_PARAM_KEYS.get(action_type)
    if allowed_keys is None:
        raise TicketVerificationError(f"Unsupported action_type: {action_type}")
    cleaned: dict[str, Any] = {}
    for key in allowed_keys:
        if key not in params or params[key] is None:
            raise TicketVerificationError(
                f"Missing required parameter '{key}' for action '{action_type}'"
            )
        cleaned[key] = params[key]
    return cleaned


def compute_params_hash(action_type: str, params: dict[str, Any]) -> str:
    """计算规范化动作参数的确定性 SHA-256 十六进制摘要。"""
    canonical = canonical_action_params(action_type, params)
    serialized = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _signing_payload(
    *,
    ticket_id: str,
    incident_id: str,
    ticket_purpose: str,
    action_type: str,
    target_service: str,
    params_hash: str,
    approver: str,
    expires_at: str,
) -> bytes:
    raw = (
        f"{ticket_id}|{incident_id}|{ticket_purpose}|{action_type}|"
        f"{target_service}|{params_hash}|{approver}|{expires_at}"
    )
    return raw.encode("utf-8")


def _compute_hmac(secret: str, payload: bytes) -> str:
    if not secret or not secret.strip():
        raise TicketVerificationError("TICKET_HMAC_SECRET must not be empty (Fail-Closed)")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def sign_ticket(
    *,
    secret: str,
    incident_id: str,
    action_type: ActionType,
    target_service: str,
    params: dict[str, Any],
    approver: str,
    ticket_purpose: TicketPurpose = "execute",
    ttl_minutes: int = 10,
    now: datetime | None = None,
) -> ApprovalTicket:
    """签发并计算 HMAC-SHA256 签名的新一次性审批票据。"""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    expires_dt = current_time + timedelta(minutes=ttl_minutes)
    expires_at = expires_dt.isoformat().replace("+00:00", "Z")
    ticket_id = f"tkt_{secrets.token_hex(6)}"
    params_hash = compute_params_hash(action_type, params)
    payload = _signing_payload(
        ticket_id=ticket_id,
        incident_id=incident_id,
        ticket_purpose=ticket_purpose,
        action_type=action_type,
        target_service=target_service,
        params_hash=params_hash,
        approver=approver,
        expires_at=expires_at,
    )
    signature = _compute_hmac(secret, payload)
    return ApprovalTicket(
        ticket_id=ticket_id,
        incident_id=incident_id,
        ticket_purpose=ticket_purpose,
        action_type=action_type,
        target_service=target_service,
        params_hash=params_hash,
        approver=approver,
        expires_at=expires_at,
        signature=signature,
    )


def verify_ticket(
    ticket: ApprovalTicket | dict[str, Any],
    *,
    secret: str,
    expected_action_type: str,
    expected_target_service: str,
    expected_params: dict[str, Any],
    now: datetime | None = None,
) -> ApprovalTicket:
    """Fail-Closed 校验票据的 HMAC 签名、TTL、动作/目标绑定与参数哈希。"""
    if not secret or not secret.strip():
        raise TicketVerificationError("TICKET_HMAC_SECRET must not be empty (Fail-Closed)")

    parsed = ticket if isinstance(ticket, ApprovalTicket) else ApprovalTicket.model_validate(ticket)

    if parsed.action_type != expected_action_type:
        raise TicketVerificationError("Ticket action_type mismatch")
    if parsed.target_service != expected_target_service:
        raise TicketVerificationError("Ticket target_service mismatch")

    expected_hash = compute_params_hash(expected_action_type, expected_params)
    if not hmac.compare_digest(parsed.params_hash, expected_hash):
        raise TicketVerificationError("Ticket params_hash mismatch")

    payload = _signing_payload(
        ticket_id=parsed.ticket_id,
        incident_id=parsed.incident_id,
        ticket_purpose=parsed.ticket_purpose,
        action_type=parsed.action_type,
        target_service=parsed.target_service,
        params_hash=parsed.params_hash,
        approver=parsed.approver,
        expires_at=parsed.expires_at,
    )
    expected_sig = _compute_hmac(secret, payload)
    if not hmac.compare_digest(parsed.signature, expected_sig):
        raise TicketVerificationError("Ticket HMAC signature invalid")

    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    expires_dt = datetime.fromisoformat(parsed.expires_at.replace("Z", "+00:00"))
    if current_time >= expires_dt:
        raise TicketVerificationError("Ticket has expired")

    return parsed
