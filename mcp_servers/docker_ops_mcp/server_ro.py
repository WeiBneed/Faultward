"""docker-ops-mcp-ro (:8104) 只读容器诊断 MCP 服务（物理上不包含任何写工具）。"""

from __future__ import annotations

import os
from typing import Any

import docker

from mcp_servers.common.server_base import build_http_app, create_mcp_server, run_mcp_http_server
from sre_agent.security.redaction import redact_env_dict, redact_text

SERVICE_NAME = "docker-ops-mcp-ro"
MAX_LOG_LINES = 50
MAX_LOG_LINE_CHARS = 500

DEFAULT_MONITORED_CONTAINERS = frozenset(
    {
        "api-gateway",
        "order-service",
        "payment-service",
        "app-postgres",
        "app-redis",
        "toxiproxy",
    }
)

mcp = create_mcp_server(SERVICE_NAME)


def _get_docker_client() -> docker.DockerClient:
    """获取本机 Docker Engine SDK 客户端。"""
    return docker.from_env()


def _parse_env_list(raw_env: list[str] | None) -> dict[str, str]:
    """将 Docker inspect 返回的 ['K=V', ...] 列表转为字典并强制脱敏。"""
    env_map: dict[str, str] = {}
    for item in raw_env or []:
        if "=" in item:
            k, v = item.split("=", 1)
            env_map[k] = v
    return redact_env_dict(env_map)


def _calc_cpu_percent(stats: dict[str, Any]) -> float:
    """根据 Docker stats 快照计算容器 CPU 使用率百分比。"""
    cpu_stats = stats.get("cpu_stats", {})
    precpu_stats = stats.get("precpu_stats", {})
    cpu_delta = (
        cpu_stats.get("cpu_usage", {}).get("total_usage", 0)
        - precpu_stats.get("cpu_usage", {}).get("total_usage", 0)
    )
    system_delta = cpu_stats.get("system_cpu_usage", 0) - precpu_stats.get("system_cpu_usage", 0)
    online_cpus = cpu_stats.get("online_cpus") or len(
        cpu_stats.get("cpu_usage", {}).get("percpu_usage") or [1]
    )
    if system_delta > 0 and cpu_delta > 0:
        return round((cpu_delta / system_delta) * online_cpus * 100.0, 2)
    return 0.0


@mcp.tool()
async def list_lab_containers() -> dict[str, Any]:
    """列出受监控目标业务与中间件容器的运行状态、健康度与重启次数摘要。"""
    client = _get_docker_client()
    containers = client.containers.list(all=True)
    items: list[dict[str, Any]] = []
    for c in containers:
        if c.name not in DEFAULT_MONITORED_CONTAINERS:
            continue
        state = c.attrs.get("State", {})
        health = state.get("Health", {}).get("Status", "none")
        items.append(
            {
                "name": c.name,
                "status": c.status,
                "health": health,
                "restart_count": int(c.attrs.get("RestartCount", 0)),
                "image": (c.image.tags[0] if c.image and c.image.tags else str(c.attrs.get("Config", {}).get("Image", ""))),
            }
        )
    return {"containers": items}


@mcp.tool()
async def inspect_container(name: str) -> dict[str, Any]:
    """查看目标容器详细运行态（含 OOMKilled、退出码、内存限额与已脱敏环境变量）。"""
    client = _get_docker_client()
    c = client.containers.get(name.strip())
    attrs = c.attrs
    state = attrs.get("State", {})
    host_config = attrs.get("HostConfig", {})
    config = attrs.get("Config", {})
    mem_bytes = int(host_config.get("Memory") or 0)
    return {
        "name": c.name,
        "status": state.get("Status", c.status),
        "exit_code": int(state.get("ExitCode", 0)),
        "oom_killed": bool(state.get("OOMKilled", False)),
        "restart_count": int(attrs.get("RestartCount", 0)),
        "started_at": state.get("StartedAt", ""),
        "finished_at": state.get("FinishedAt", ""),
        "mem_limit_mb": round(mem_bytes / (1024 * 1024), 2) if mem_bytes > 0 else None,
        "env": _parse_env_list(config.get("Env")),
    }


@mcp.tool()
async def get_container_stats(name: str) -> dict[str, Any]:
    """采集目标容器单次 CPU 与内存占用快照。"""
    client = _get_docker_client()
    c = client.containers.get(name.strip())
    stats = c.stats(stream=False)
    mem_stats = stats.get("memory_stats", {})
    usage = int(mem_stats.get("usage", 0))
    limit = int(mem_stats.get("limit", 1)) or 1
    return {
        "name": c.name,
        "cpu_pct": _calc_cpu_percent(stats),
        "mem_usage_mb": round(usage / (1024 * 1024), 2),
        "mem_limit_mb": round(limit / (1024 * 1024), 2),
        "mem_pct": round((usage / limit) * 100.0, 2),
    }


@mcp.tool()
async def get_container_logs_tail(name: str, lines: int = 30) -> dict[str, Any]:
    """读取目标容器 Docker 引擎尾部日志（脱敏并截断），用于启动崩溃兜底取证。"""
    safe_lines = min(max(lines, 1), MAX_LOG_LINES)
    client = _get_docker_client()
    c = client.containers.get(name.strip())
    raw_bytes: bytes = c.logs(tail=safe_lines, timestamps=True)
    text = raw_bytes.decode("utf-8", errors="replace")
    sanitized = [
        redact_text(line)[:MAX_LOG_LINE_CHARS]
        for line in text.splitlines()
        if line.strip()
    ]
    return {"name": c.name, "lines": sanitized}


def create_app():
    """构建带 RO Bearer 鉴权的 ASGI 应用实例。"""
    return build_http_app(mcp, service_name=SERVICE_NAME, scope="ro")


def main() -> None:
    """以独立 streamable-http 服务启动 docker-ops-mcp-ro (:8104)。"""
    port = int(os.getenv("DOCKER_OPS_MCP_RO_PORT", "8104"))
    run_mcp_http_server(mcp, service_name=SERVICE_NAME, scope="ro", port=port)


if __name__ == "__main__":
    main()
