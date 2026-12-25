"""靶场微服务受控故障注入开关与双版本行为切换单元测试。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lab.services.api_gateway.faults import register_gateway_faults
from lab.services.order_service.app import calculate_discount_cents
from lab.services.order_service.faults import register_order_faults
from lab.services.payment_service.faults import (
    maybe_apply_payment_fault,
    register_payment_faults,
)


def test_fault_routes_not_mounted_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAB_FAULT_INJECTION_ENABLED", "false")
    app = FastAPI()
    register_gateway_faults(app)
    register_order_faults(app)
    register_payment_faults(app)

    client = TestClient(app)
    assert client.post("/debug/fault/block-io", json={"seconds": 1.0}).status_code == 404
    assert client.post("/debug/fault/retry-storm", json={"enabled": True}).status_code == 404
    assert client.post("/debug/fault/rate-limit", json={"ratio": 1.0}).status_code == 404


def test_fault_routes_work_and_reset_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAB_FAULT_INJECTION_ENABLED", "true")

    gw_app = FastAPI()
    gw_state = register_gateway_faults(gw_app)
    gw_client = TestClient(gw_app)
    assert gw_client.post("/debug/fault/block-io", json={"seconds": 2.5}).status_code == 200
    assert gw_state.block_io_seconds == 2.5
    assert gw_client.post("/debug/fault/reset").status_code == 200
    assert gw_state.block_io_seconds == 0.0

    ord_app = FastAPI()
    ord_state = register_order_faults(ord_app)
    ord_client = TestClient(ord_app)
    assert (
        ord_client.post("/debug/fault/retry-storm", json={"enabled": True, "attempts": 5}).status_code
        == 200
    )
    assert ord_state.retry_storm_enabled is True
    assert ord_state.retry_storm_attempts == 5
    assert ord_client.post("/debug/fault/reset").status_code == 200
    assert ord_state.retry_storm_enabled is False

    pay_app = FastAPI()
    pay_state = register_payment_faults(pay_app)
    pay_client = TestClient(pay_app)
    assert (
        pay_client.post("/debug/fault/rate-limit", json={"ratio": 1.0, "delay_ms": 0}).status_code
        == 200
    )
    assert pay_state.rate_limit_ratio == 1.0
    assert pay_client.post("/debug/fault/reset").status_code == 200
    assert pay_state.rate_limit_ratio == 0.0


async def test_payment_rate_limit_raises_429_when_ratio_is_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LAB_FAULT_INJECTION_ENABLED", "true")
    pay_app = FastAPI()
    pay_state = register_payment_faults(pay_app)
    pay_state.rate_limit_ratio = 1.0

    with pytest.raises(Exception) as exc_info:
        await maybe_apply_payment_fault(pay_state)
    assert getattr(exc_info.value, "status_code", None) == 429


def test_order_pricing_dual_version_switch() -> None:
    assert calculate_discount_cents(1000, 2, "v1-stable") == 1900
    with pytest.raises(ZeroDivisionError):
        calculate_discount_cents(1000, 2, "v2-buggy")
