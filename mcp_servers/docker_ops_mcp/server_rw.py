"""docker-ops-mcp-rw (:8105) 受控写操作 MCP 服务（独立 RW Token + HMAC 票据 + 原子防重放 + 冷却锁）。"""

from __future__ import annotations

import os
from typing import Any

from mcp_servers.common.server_base import build_http_app, create_mcp_server, run_mcp_http_server
from mcp_servers.docker_ops_mcp.guard import (
    validate_redis_prefix,
    validate_write_target,
    verify_and_consume_ticket_in_db,
)
from mcp_servers.docker_ops_mcp.operator import (
    execute_flush_redis_prefix,
    execute_restart_container,
    execute_rollback_service,
    execute_start_container,
)

SERVICE_NAME = "docker-ops-mcp-rw"

mcp = create_mcp_server(SERVICE_NAME)


@mcp.tool()
async def restart_container(name: str, ticket: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    """携带一次性审批票据受控重启白名单容器。"""
    target = validate_write_target(name)
    await verify_and_consume_ticket_in_db(
        ticket=ticket,
        expected_action_type="restart_container",
        expected_target_service=target,
        expected_params={"name": target},
        dry_run=dry_run,
    )
    return execute_restart_container(target, dry_run=dry_run)


@mcp.tool()
async def start_container(name: str, ticket: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    """携带一次性审批票据受控拉起已停止的白名单容器。"""
    target = validate_write_target(name)
    await verify_and_consume_ticket_in_db(
        ticket=ticket,
        expected_action_type="start_container",
        expected_target_service=target,
        expected_params={"name": target},
        dry_run=dry_run,
    )
    return execute_start_container(target, dry_run=dry_run)


@mcp.tool()
async def rollback_service(
    name: str,
    target_version: str,
    ticket: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    """携带一次性审批票据受控回滚容器版本/配置（支持 v1-stable 与 previous 补偿快照）。"""
    target = validate_write_target(name)
    verified = await verify_and_consume_ticket_in_db(
        ticket=ticket,
        expected_action_type="rollback_service",
        expected_target_service=target,
        expected_params={"name": target, "target_version": target_version},
        dry_run=dry_run,
    )
    return execute_rollback_service(
        target,
        target_version,
        incident_id=verified.incident_id,
        dry_run=dry_run,
    )


@mcp.tool()
async def flush_redis_prefix(
    prefix: str,
    ticket: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    """携带一次性审批票据按安全前缀分批清理靶场 Redis 缓存。"""
    safe_prefix = validate_redis_prefix(prefix)
    await verify_and_consume_ticket_in_db(
        ticket=ticket,
        expected_action_type="flush_redis_prefix",
        expected_target_service="app-redis",
        expected_params={"prefix": safe_prefix},
        dry_run=dry_run,
    )
    return execute_flush_redis_prefix(safe_prefix, dry_run=dry_run)


def create_app():
    """构建带独立 RW Bearer 鉴权的 ASGI 应用实例。"""
    return build_http_app(mcp, service_name=SERVICE_NAME, scope="rw")


def main() -> None:
    """以独立 streamable-http 服务启动 docker-ops-mcp-rw (:8105)。"""
    port = int(os.getenv("DOCKER_OPS_MCP_RW_PORT", "8105"))
    run_mcp_http_server(mcp, service_name=SERVICE_NAME, scope="rw", port=port)


if __name__ == "__main__":
    main()
