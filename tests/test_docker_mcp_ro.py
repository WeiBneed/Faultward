"""docker-ops-mcp-ro 只读隔离、环境变量脱敏与日志截断单元测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from mcp_servers.common.server_base import build_http_app
from mcp_servers.docker_ops_mcp import server_ro
from sre_agent.security.redaction import REDACTED


def test_ro_server_exposes_only_read_tools() -> None:
    app = build_http_app(
        server_ro.mcp,
        service_name=server_ro.SERVICE_NAME,
        scope="ro",
        expected_token="ro-token-test",
    )
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer ro-token-test",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert resp.status_code == 200
        tool_names = {t["name"] for t in resp.json()["result"]["tools"]}
        assert tool_names == {
            "list_lab_containers",
            "inspect_container",
            "get_container_stats",
            "get_container_logs_tail",
        }


async def test_inspect_container_redacts_secrets_and_reports_oom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_container = SimpleNamespace(
        name="order-service",
        status="exited",
        attrs={
            "RestartCount": 2,
            "State": {
                "Status": "exited",
                "ExitCode": 137,
                "OOMKilled": True,
                "StartedAt": "2026-12-25T10:00:00Z",
                "FinishedAt": "2026-12-25T10:02:00Z",
            },
            "HostConfig": {"Memory": 256 * 1024 * 1024},
            "Config": {
                "Env": [
                    "APP_VERSION=v2-buggy",
                    "DATABASE_URL=postgresql://lab:superSecret@app-postgres:5432/orders_db",
                    "OPENAI_API_KEY=sk-123456",
                ]
            },
        },
    )
    fake_client = MagicMock()
    fake_client.containers.get.return_value = fake_container
    monkeypatch.setattr(server_ro, "_get_docker_client", lambda: fake_client)

    result = await server_ro.inspect_container("order-service")
    assert result["oom_killed"] is True
    assert result["exit_code"] == 137
    assert result["mem_limit_mb"] == 256.0
    assert result["env"]["APP_VERSION"] == "v2-buggy"
    assert result["env"]["OPENAI_API_KEY"] == REDACTED
    assert "superSecret" not in result["env"]["DATABASE_URL"]


async def test_get_container_logs_tail_redacts_and_truncates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_line = "ERROR Bearer secretTok123 " + ("x" * 700)
    fake_container = SimpleNamespace(
        name="order-service",
        logs=MagicMock(return_value=long_line.encode("utf-8")),
    )
    fake_client = MagicMock()
    fake_client.containers.get.return_value = fake_container
    monkeypatch.setattr(server_ro, "_get_docker_client", lambda: fake_client)

    result = await server_ro.get_container_logs_tail("order-service", lines=200)
    # 验证最大行数被硬限制在 50
    fake_container.logs.assert_called_once_with(tail=50, timestamps=True)
    assert len(result["lines"]) == 1
    assert "secretTok123" not in result["lines"][0]
    assert len(result["lines"][0]) <= 500
