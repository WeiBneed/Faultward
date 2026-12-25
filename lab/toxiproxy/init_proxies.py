"""Toxiproxy 代理幂等初始化脚本：确保 payment_proxy 指向 payment-service:8002。"""

from __future__ import annotations

import os
import sys

import httpx

TOXIPROXY_API = os.getenv("TOXIPROXY_URL", "http://localhost:8474").rstrip("/")
PROXY_SPEC = {
    "name": "payment_proxy",
    "listen": "0.0.0.0:18002",
    "upstream": "payment-service:8002",
    "enabled": True,
}


def ensure_payment_proxy(base_url: str = TOXIPROXY_API) -> dict:
    """幂等创建或校验 payment_proxy 代理配置。"""
    with httpx.Client(timeout=5.0) as client:
        resp = client.get(f"{base_url}/proxies/{PROXY_SPEC['name']}")
        if resp.status_code == 200:
            return resp.json()
        create_resp = client.post(f"{base_url}/proxies", json=PROXY_SPEC)
        create_resp.raise_for_status()
        return create_resp.json()


def main() -> None:
    """CLI 入口。"""
    result = ensure_payment_proxy()
    print(f"Toxiproxy ready: {result['name']} ({result['listen']} -> {result['upstream']})")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Toxiproxy init failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
