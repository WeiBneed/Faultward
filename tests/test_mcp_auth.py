"""MCP streamable-http 公共基座与 Fail-Closed Bearer 鉴权单元测试。"""

from __future__ import annotations

from starlette.testclient import TestClient

from mcp_servers.common.server_base import build_http_app, create_mcp_server


def _build_demo_app(*, scope: str = "ro", token: str = "ro-secret-token"):
    server = create_mcp_server("demo-mcp")

    @server.tool()
    async def ping_tool(msg: str) -> dict[str, str]:
        """示例只读工具。"""
        return {"echo": msg}

    return build_http_app(
        server,
        service_name="demo-mcp",
        scope=scope,  # type: ignore[arg-type]
        expected_token=token,
    )


def test_health_endpoint_accessible_without_auth() -> None:
    app = _build_demo_app(scope="ro", token="ro-secret-token")
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok", "service": "demo-mcp", "scope": "ro"}


def test_mcp_rejects_missing_or_invalid_bearer_token() -> None:
    app = _build_demo_app(scope="rw", token="rw-secret-token")
    with TestClient(app) as client:
        # 1. 无 Authorization 头
        r1 = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r1.status_code == 401
        assert r1.json()["code"] == "ERR_UNAUTHORIZED"

        # 2. 使用 RO Token 访问 RW 服务被拦截
        r2 = client.post(
            "/mcp",
            headers={"Authorization": "Bearer ro-secret-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert r2.status_code == 401


def test_mcp_fail_closed_when_server_token_empty() -> None:
    app = _build_demo_app(scope="ro", token="")
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            headers={"Authorization": "Bearer anything"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert resp.status_code == 401
        assert "Fail-Closed" in resp.json()["message"]


def test_mcp_allows_valid_bearer_and_lists_registered_tool() -> None:
    app = _build_demo_app(scope="ro", token="ro-secret-token")
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer ro-secret-token",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert resp.status_code == 200
        data = resp.json()
        tool_names = [t["name"] for t in data["result"]["tools"]]
        assert "ping_tool" in tool_names
