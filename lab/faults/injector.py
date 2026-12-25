"""标准化故障剧本注入、告警等待与自动清理恢复执行器（`python -m lab.faults.injector`）。"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

import docker
import httpx
import yaml

SCENARIOS_DIR = Path(__file__).resolve().parents[2] / "eval" / "scenarios"
PROMETHEUS_URL = "http://localhost:9090"
TOXIPROXY_URL = "http://localhost:8474"

# 容器环境变量还原用的进程内基线缓存（按容器名保存）
_SAVED_CONTAINER_ENVS: dict[str, list[str]] = {}


def load_scenario(scenario_id: str, scenarios_dir: Path = SCENARIOS_DIR) -> dict[str, Any]:
    """按场景编号（如 F11）加载对应的 YAML 故障剧本。"""
    matches = sorted(scenarios_dir.glob(f"{scenario_id}_*.yaml"))
    if not matches:
        raise FileNotFoundError(f"未找到场景剧本: {scenario_id} (目录: {scenarios_dir})")
    return yaml.safe_load(matches[0].read_text(encoding="utf-8"))


def _replace_container_env(service: str, env_updates: dict[str, str] | None) -> None:
    """基于 Docker Engine SDK 保留原 Compose 网络、命名卷、端口与限额，原子替换容器环境变量。"""
    client = docker.from_env()
    old = client.containers.get(service)
    attrs = old.attrs
    config = attrs["Config"]
    host_config = attrs["HostConfig"]
    networks = attrs["NetworkSettings"]["Networks"]

    current_env: list[str] = list(config.get("Env") or [])
    if env_updates is not None:
        if service not in _SAVED_CONTAINER_ENVS:
            _SAVED_CONTAINER_ENVS[service] = list(current_env)
        env_map: dict[str, str] = {}
        for item in current_env:
            if "=" in item:
                k, v = item.split("=", 1)
                env_map[k] = v
        env_map.update(env_updates)
        new_env = [f"{k}={v}" for k, v in env_map.items()]
    else:
        saved = _SAVED_CONTAINER_ENVS.pop(service, None)
        if saved is not None:
            new_env = saved
        else:
            # 兜底：若跨进程恢复，则将 APP_VERSION 重置为 v1-stable
            env_map = dict(item.split("=", 1) for item in current_env if "=" in item)
            env_map["APP_VERSION"] = "v1-stable"
            new_env = [f"{k}={v}" for k, v in env_map.items()]

    # 提取原端口映射
    ports: dict[str, Any] = {}
    for container_port, bindings in (host_config.get("PortBindings") or {}).items():
        if bindings:
            ports[container_port] = int(bindings[0]["HostPort"])

    # 提取命名卷绑定（目标微服务零宿主机相对路径挂载）
    binds = list(host_config.get("Binds") or [])
    tmpfs = host_config.get("Tmpfs") or None
    mem_limit = host_config.get("Memory") or None
    image_name = config["Image"]
    command = config.get("Cmd")
    labels = config.get("Labels") or {}

    primary_net = next(iter(networks.keys()))
    old.stop(timeout=5)
    old.remove(force=True)

    new_container = client.containers.create(
        image=image_name,
        name=service,
        command=command,
        environment=new_env,
        labels=labels,
        ports=ports or None,
        volumes=binds or None,
        tmpfs=tmpfs,
        mem_limit=mem_limit if mem_limit and mem_limit > 0 else None,
        network=primary_net,
        detach=True,
    )
    # 恢复原有网络别名，确保 Compose 内部 DNS（如 http://order-service:8001）连通
    net_obj = client.networks.get(primary_net)
    net_obj.disconnect(new_container)
    net_obj.connect(new_container, aliases=[service])
    new_container.start()


def _run_step(step: dict[str, Any]) -> None:
    """执行单条注入或清理步骤。"""
    step_type = step["type"]
    if step_type == "http_call":
        method = step.get("method", "POST").upper()
        with httpx.Client(timeout=10.0) as client:
            resp = client.request(method, step["url"], json=step.get("body"))
            resp.raise_for_status()
    elif step_type == "docker_stop":
        docker.from_env().containers.get(step["service"]).stop(timeout=5)
    elif step_type == "docker_start":
        docker.from_env().containers.get(step["service"]).start()
    elif step_type == "docker_restart":
        docker.from_env().containers.get(step["service"]).restart(timeout=10)
    elif step_type == "container_env_override":
        _replace_container_env(step["service"], step["env"])
    elif step_type == "container_env_restore":
        _replace_container_env(step["service"], None)
    elif step_type == "toxiproxy_toxic":
        proxy = step.get("proxy", "payment_proxy")
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(f"{TOXIPROXY_URL}/proxies/{proxy}/toxics", json=step["toxic"])
            resp.raise_for_status()
    elif step_type == "toxiproxy_clear":
        proxy = step.get("proxy", "payment_proxy")
        with httpx.Client(timeout=5.0) as client:
            toxics = client.get(f"{TOXIPROXY_URL}/proxies/{proxy}/toxics").json()
            for item in toxics:
                client.delete(f"{TOXIPROXY_URL}/proxies/{proxy}/toxics/{item['name']}")
    elif step_type == "wait_healthy":
        urls = step.get(
            "health_urls",
            [
                "http://localhost:18000/health",
                "http://localhost:8001/health",
                "http://localhost:8002/health",
            ],
        )
        deadline = time.monotonic() + float(step.get("timeout_seconds", 60))
        with httpx.Client(timeout=3.0) as client:
            while time.monotonic() < deadline:
                all_ok = True
                for url in urls:
                    try:
                        if client.get(url).status_code != 200:
                            all_ok = False
                            break
                    except httpx.HTTPError:
                        all_ok = False
                        break
                if all_ok:
                    return
                time.sleep(2.0)
        raise TimeoutError(f"等待服务恢复健康超时: {urls}")
    else:
        raise ValueError(f"不支持的剧本步骤类型: {step_type}")


def wait_for_firing_alert(expected_any_of: list[str], timeout_seconds: int = 90) -> str:
    """轮询 Prometheus 告警接口，直到任一预期告警进入 firing 状态。"""
    deadline = time.monotonic() + timeout_seconds
    expected_set = set(expected_any_of)
    with httpx.Client(timeout=5.0) as client:
        while time.monotonic() < deadline:
            data = client.get(f"{PROMETHEUS_URL}/api/v1/alerts").json()
            for alert in data.get("data", {}).get("alerts", []):
                name = alert.get("labels", {}).get("alertname", "")
                if alert.get("state") == "firing" and name in expected_set:
                    return name
            time.sleep(3.0)
    raise TimeoutError(f"在 {timeout_seconds}s 内未触发预期告警: {expected_any_of}")


def run_smoke_test(scenario_id: str) -> None:
    """执行单场景完整冒烟测试：注入故障 -> 等待告警 firing -> 清理恢复。"""
    scenario = load_scenario(scenario_id)
    print(f"[SMOKE] 开始场景 {scenario['id']} ({scenario['name']})")

    t0 = time.monotonic()
    for step in scenario["inject"]["steps"]:
        _run_step(step)
    print(f"[SMOKE] 故障注入完成 ({time.monotonic() - t0:.1f}s)，等待 Prometheus 告警...")

    try:
        wait_cfg = scenario["wait_for_alert"]
        fired = wait_for_firing_alert(
            wait_cfg["expected_any_of"],
            timeout_seconds=int(wait_cfg.get("timeout_seconds", 90)),
        )
        print(f"[SMOKE] 告警已触发: {fired} (总耗时 {time.monotonic() - t0:.1f}s)")
    finally:
        t_clean = time.monotonic()
        for step in scenario["cleanup"]["steps"]:
            _run_step(step)
        print(f"[SMOKE] 环境已清理并恢复健康 ({time.monotonic() - t_clean:.1f}s)")


def main() -> None:
    """CLI 入口。"""
    parser = argparse.ArgumentParser(description="Faultward 靶场故障注入执行器")
    parser.add_argument("--scenario", required=True, help="场景 ID，例如 F11")
    parser.add_argument("--smoke-test", action="store_true", help="执行注入->等待告警->恢复闭环")
    parser.add_argument("--action", choices=["inject", "cleanup"], help="单独执行注入或清理")
    args = parser.parse_args()

    if args.smoke_test:
        run_smoke_test(args.scenario)
        return

    scenario = load_scenario(args.scenario)
    if args.action == "inject":
        for step in scenario["inject"]["steps"]:
            _run_step(step)
        print(f"已注入场景: {args.scenario}")
    elif args.action == "cleanup":
        for step in scenario["cleanup"]["steps"]:
            _run_step(step)
        print(f"已清理场景: {args.scenario}")
    else:
        parser.error("请指定 --smoke-test 或 --action inject|cleanup")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
