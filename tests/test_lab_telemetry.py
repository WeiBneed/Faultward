"""靶场微服务公共遥测 SDK（OTel + Prometheus/psutil + JSON 日志）单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lab.services.common.telemetry import setup_telemetry


def test_setup_telemetry_exposes_metrics_and_writes_trace_json_logs(tmp_path: Path) -> None:
    app = FastAPI()
    disk_dir = tmp_path / "lab_disk"
    disk_dir.mkdir()

    logger = setup_telemetry(
        app,
        service_name="test-order-service",
        app_version="v1-stable",
        log_dir=tmp_path,
        disk_monitor_path=str(disk_dir),
    )

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        logger.info("收到测试请求")
        return {"status": "ok"}

    with TestClient(app) as client:
        resp = client.get("/ping")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

        metrics_resp = client.get("/metrics")
        assert metrics_resp.status_code == 200
        body = metrics_resp.text
        assert "app_active_requests" in body
        assert "app_process_memory_rss_bytes" in body
        assert "app_process_cpu_percent" in body
        assert "app_disk_free_bytes" in body
        assert 'service="test-order-service"' in body

    log_file = tmp_path / "test-order-service.jsonl"
    assert log_file.exists()
    lines = [line for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) >= 1

    record = json.loads(lines[-1])
    assert record["service"] == "test-order-service"
    assert record["version"] == "v1-stable"
    assert record["msg"] == "收到测试请求"
    assert len(record["trace_id"]) == 32
    assert record["trace_id"] != "0" * 32
