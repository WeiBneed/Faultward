"""docker-ops-mcp-rw 底层受控容器与 Redis 执行器（基于 Docker SDK，零宿主机路径依赖）。"""

from __future__ import annotations

import os
from typing import Any

import docker
import redis

# 白名单服务的预置稳定环境变量规格（用于 F09/F10/F11 配置与版本回滚）
STABLE_ENV_SPECS: dict[str, dict[str, str]] = {
    "order-service": {
        "APP_VERSION": "v1-stable",
        "DATABASE_URL": "postgresql://lab:lab@app-postgres:5432/orders_db",
        "REDIS_URL": "redis://app-redis:6379/0",
        "PAYMENT_SERVICE_URL": "http://toxiproxy:18002",
    },
    "api-gateway": {
        "APP_VERSION": "v1-stable",
        "ORDER_SERVICE_URL": "http://order-service:8001",
    },
    "payment-service": {
        "APP_VERSION": "v1-stable",
    },
}

# 按 (incident_id, service) 缓存正向执行前的完整环境变量快照，供 target_version="previous" 补偿还原
_BEFORE_ENV_SNAPSHOTS: dict[tuple[str, str], list[str]] = {}


def execute_restart_container(name: str, *, dry_run: bool = False) -> dict[str, Any]:
    """重启目标容器并返回操作前后状态摘要。"""
    client = docker.from_env()
    container = client.containers.get(name)
    before = {"status": container.status}
    if dry_run:
        return {
            "executed": False,
            "dry_run": True,
            "action_type": "restart_container",
            "target_service": name,
            "before_state": before,
            "after_state": before,
            "detail": f"[DRY-RUN] 将重启容器 {name}",
        }
    container.restart(timeout=10)
    container.reload()
    return {
        "executed": True,
        "dry_run": False,
        "action_type": "restart_container",
        "target_service": name,
        "before_state": before,
        "after_state": {"status": container.status},
        "detail": f"已重启容器 {name}",
    }


def execute_start_container(name: str, *, dry_run: bool = False) -> dict[str, Any]:
    """拉起已停止的目标容器（如 app-postgres / app-redis）。"""
    client = docker.from_env()
    container = client.containers.get(name)
    before = {"status": container.status}
    if dry_run:
        return {
            "executed": False,
            "dry_run": True,
            "action_type": "start_container",
            "target_service": name,
            "before_state": before,
            "after_state": before,
            "detail": f"[DRY-RUN] 将拉起容器 {name}",
        }
    container.start()
    container.reload()
    return {
        "executed": True,
        "dry_run": False,
        "action_type": "start_container",
        "target_service": name,
        "before_state": before,
        "after_state": {"status": container.status},
        "detail": f"已拉起容器 {name}",
    }


def execute_rollback_service(
    name: str,
    target_version: str,
    *,
    incident_id: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """基于 Docker Engine SDK 保留原 Compose 网络/别名/命名卷，原子切换至稳定规格或 previous 快照。"""
    client = docker.from_env()
    old = client.containers.get(name)
    attrs = old.attrs
    config = attrs["Config"]
    host_config = attrs["HostConfig"]
    networks = attrs["NetworkSettings"]["Networks"]

    current_env: list[str] = list(config.get("Env") or [])
    env_map = dict(item.split("=", 1) for item in current_env if "=" in item)
    before_state = {
        "status": old.status,
        "app_version": env_map.get("APP_VERSION", "unknown"),
    }

    if dry_run:
        return {
            "executed": False,
            "dry_run": True,
            "action_type": "rollback_service",
            "target_service": name,
            "before_state": before_state,
            "after_state": before_state,
            "detail": f"[DRY-RUN] 将把 {name} 回滚至 {target_version}",
        }

    snap_key = (incident_id, name)
    if target_version == "previous":
        saved = _BEFORE_ENV_SNAPSHOTS.pop(snap_key, None)
        if saved is None:
            raise RuntimeError(f"未找到工单 {incident_id} 服务 {name} 的 before_state 补偿快照")
        new_env = saved
    else:
        _BEFORE_ENV_SNAPSHOTS[snap_key] = list(current_env)
        stable_updates = dict(STABLE_ENV_SPECS.get(name, {}))
        stable_updates["APP_VERSION"] = target_version
        env_map.update(stable_updates)
        new_env = [f"{k}={v}" for k, v in env_map.items()]

    ports: dict[str, Any] = {}
    for container_port, bindings in (host_config.get("PortBindings") or {}).items():
        if bindings:
            ports[container_port] = int(bindings[0]["HostPort"])

    binds = list(host_config.get("Binds") or [])
    tmpfs = host_config.get("Tmpfs") or None
    mem_limit = host_config.get("Memory") or None
    primary_net = next(iter(networks.keys()))

    old.stop(timeout=5)
    old.remove(force=True)

    new_container = client.containers.create(
        image=config["Image"],
        name=name,
        command=config.get("Cmd"),
        environment=new_env,
        labels=config.get("Labels") or {},
        ports=ports or None,
        volumes=binds or None,
        tmpfs=tmpfs,
        mem_limit=mem_limit if mem_limit and mem_limit > 0 else None,
        network=primary_net,
        detach=True,
    )
    net_obj = client.networks.get(primary_net)
    net_obj.disconnect(new_container)
    net_obj.connect(new_container, aliases=[name])
    new_container.start()
    new_container.reload()

    new_env_map = dict(item.split("=", 1) for item in new_env if "=" in item)
    after_state = {
        "status": new_container.status,
        "app_version": new_env_map.get("APP_VERSION", target_version),
    }
    return {
        "executed": True,
        "dry_run": False,
        "action_type": "rollback_service",
        "target_service": name,
        "before_state": before_state,
        "after_state": after_state,
        "detail": f"已在原 Compose 网络内将容器 {name} 原子替换至 {target_version}",
    }


def execute_flush_redis_prefix(prefix: str, *, dry_run: bool = False) -> dict[str, Any]:
    """使用 SCAN + 分批 DEL 清理目标 Redis 中指定安全前缀的 Key（绝不执行 FLUSHALL）。"""
    redis_url = os.getenv("LAB_REDIS_URL", "redis://localhost:6379/0")
    r = redis.from_url(redis_url, decode_responses=True, socket_timeout=5.0)
    pattern = f"{prefix}*"
    matched_keys = list(r.scan_iter(match=pattern, count=200))

    if dry_run:
        return {
            "executed": False,
            "dry_run": True,
            "action_type": "flush_redis_prefix",
            "target_service": "app-redis",
            "before_state": {"matched_keys": len(matched_keys)},
            "after_state": {"matched_keys": len(matched_keys)},
            "detail": f"[DRY-RUN] 将清理前缀 {prefix!r} 共 {len(matched_keys)} 个 Key",
        }

    deleted = 0
    batch_size = 200
    for i in range(0, len(matched_keys), batch_size):
        batch = matched_keys[i : i + batch_size]
        if batch:
            deleted += int(r.delete(*batch))

    return {
        "executed": True,
        "dry_run": False,
        "action_type": "flush_redis_prefix",
        "target_service": "app-redis",
        "before_state": {"matched_keys": len(matched_keys)},
        "after_state": {"deleted_keys": deleted},
        "detail": f"已按前缀 {prefix!r} 分批清理 {deleted} 个 Redis Key",
    }
