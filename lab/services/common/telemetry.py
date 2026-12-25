"""靶场微服务公共遥测 SDK：一键挂载 OpenTelemetry、Prometheus/psutil 与 JSON 链路日志。"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import psutil
from fastapi import FastAPI, Request, Response
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import Gauge
from prometheus_fastapi_instrumentator import Instrumentator

# 全局进程与业务自定义指标（按 service 标签区分，规避 Windows WSL2 cAdvisor 标签缺失）
APP_ACTIVE_REQUESTS = Gauge(
    "app_active_requests",
    "当前服务正在处理的活跃 HTTP 请求数",
    labelnames=("service",),
)
APP_PROCESS_MEMORY_RSS_BYTES = Gauge(
    "app_process_memory_rss_bytes",
    "进程常驻内存占用字节数 (psutil RSS)",
    labelnames=("service",),
)
APP_PROCESS_CPU_PERCENT = Gauge(
    "app_process_cpu_percent",
    "进程 CPU 使用率百分比 (psutil)",
    labelnames=("service",),
)
APP_DISK_FREE_BYTES = Gauge(
    "app_disk_free_bytes",
    "监控目录可用磁盘空间字节数",
    labelnames=("service", "path"),
)


class JsonTraceFormatter(logging.Formatter):
    """单行 JSON 日志格式化器，自动注入当前 OpenTelemetry Span 的 trace_id。"""

    def __init__(self, *, service_name: str, app_version: str) -> None:
        super().__init__()
        self._service_name = service_name
        self._app_version = app_version

    def format(self, record: logging.LogRecord) -> str:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span is not None else None
        trace_id = f"{ctx.trace_id:032x}" if ctx is not None and ctx.is_valid else "0" * 32
        payload: dict[str, object] = {
            "ts": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "service": self._service_name,
            "version": self._app_version,
            "trace_id": trace_id,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_json_logger(
    *,
    service_name: str,
    app_version: str,
    log_dir: str | Path | None = None,
) -> logging.Logger:
    """配置同时输出到 stdout 与共享日志卷（<log_dir>/<service>.jsonl）的 JSON Logger。"""
    logger = logging.getLogger(f"faultward.lab.{service_name}")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    # 避免重复挂载处理器
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    formatter = JsonTraceFormatter(service_name=service_name, app_version=app_version)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if log_dir is not None:
        log_path = Path(log_dir)
        log_path.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_path / f"{service_name}.jsonl", encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


def setup_telemetry(
    app: FastAPI,
    *,
    service_name: str,
    app_version: str = "v1-stable",
    log_dir: str | Path | None = None,
    disk_monitor_path: str | None = None,
    otlp_endpoint: str | None = None,
) -> logging.Logger:
    """为靶场 FastAPI 应用一键装配 OTel 追踪、Prometheus/psutil 指标与 JSON 链路日志。"""
    # 1. 初始化 OpenTelemetry TracerProvider（若指定 OTLP 地址则上报至 Tempo）
    resource = Resource.create({"service.name": service_name, "service.version": app_version})
    provider = TracerProvider(resource=resource)
    resolved_otlp = otlp_endpoint or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if resolved_otlp:
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=resolved_otlp)))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)

    # 2. 配置结构化 JSON 日志
    resolved_log_dir = log_dir if log_dir is not None else os.getenv("APP_LOG_DIR")
    logger = configure_json_logger(
        service_name=service_name,
        app_version=app_version,
        log_dir=resolved_log_dir,
    )

    # 3. 挂载 HTTP 活跃请求数与 psutil/磁盘指标刷新中间件
    process = psutil.Process(os.getpid())
    process.cpu_percent(interval=None)
    resolved_disk_path = disk_monitor_path or os.getenv("DISK_MONITOR_PATH", "/tmp/lab_disk")

    def _refresh_runtime_gauges() -> None:
        APP_PROCESS_MEMORY_RSS_BYTES.labels(service=service_name).set(process.memory_info().rss)
        APP_PROCESS_CPU_PERCENT.labels(service=service_name).set(process.cpu_percent(interval=None))
        target_disk = resolved_disk_path if Path(resolved_disk_path).exists() else "."
        APP_DISK_FREE_BYTES.labels(service=service_name, path=resolved_disk_path).set(
            shutil.disk_usage(target_disk).free
        )

    @app.middleware("http")
    async def _track_active_requests(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path == "/metrics":
            _refresh_runtime_gauges()
            return await call_next(request)

        APP_ACTIVE_REQUESTS.labels(service=service_name).inc()
        try:
            return await call_next(request)
        finally:
            APP_ACTIVE_REQUESTS.labels(service=service_name).dec()

    # 4. 暴露标准 /metrics 端点供 Prometheus 每 5 秒抓取
    Instrumentator(should_group_status_codes=False).instrument(app).expose(
        app, endpoint="/metrics", include_in_schema=False
    )
    _refresh_runtime_gauges()
    return logger
