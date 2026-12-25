# 演练靶场 3 个业务微服务共享构建镜像（api-gateway / order-service / payment-service）
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

# 仅安装靶场微服务运行所需的轻量依赖，不耦合 Agent 核心包
RUN pip install --no-cache-dir \
    fastapi>=0.115.0 \
    uvicorn[standard]>=0.32.0 \
    httpx>=0.27.2 \
    pydantic>=2.9.0 \
    psycopg[binary]>=3.2.0 \
    psycopg-pool>=3.2.0 \
    redis>=5.2.0 \
    psutil>=6.1.0 \
    prometheus-fastapi-instrumentator>=7.0.0 \
    opentelemetry-sdk>=1.28.0 \
    opentelemetry-exporter-otlp-proto-http>=1.28.0 \
    opentelemetry-instrumentation-fastapi>=0.49b0 \
    opentelemetry-instrumentation-httpx>=0.49b0

COPY lab/__init__.py /app/lab/__init__.py
COPY lab/services /app/lab/services
COPY lab/loadgen /app/lab/loadgen

# 默认启动入口由 docker-compose.yml 按服务分别覆盖
CMD ["uvicorn", "lab.services.api_gateway.app:app", "--host", "0.0.0.0", "--port", "8000"]
