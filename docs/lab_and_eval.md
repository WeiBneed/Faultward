# Faultward — 微服务故障演练靶场与自动化评测基准规格

> **目标**：构建一套**零 Kubernetes 开销、适配 16GB RAM Windows + Docker Desktop 开发机、一键可复现**的容器化微服务可观测演练靶场（`lab/`），配套覆盖 5 大故障类别的 **18 个标准化故障剧本（10 Dev / 8 Holdout）**、独立自动回滚演练用例及 **Live / Snapshot 双模自动化评测套件**（`eval/`）。

---

## 1. 演练靶场容器拓扑与资源预算

整套容器通过 Docker Compose Profiles（`lab`、`agent-deps`、`agent`、`ui`）按需编排，**全量同时拉起时 `mem_limit` 总和约 `3,440 MB`（控制在 `≤ 3.5 GB` 以内，其中 `lab` 约 `2.2 GB`，`agent + ui` 约 `1.2 GB`）**。

### 1.1 容器与端口清单

| 服务名 | 角色说明 | 宿主机端口 | 容器端口 | Profile | `mem_limit` | 关键工程约束 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| `api-gateway` | 演练入口网关（FastAPI + OTel） | `18000` | `8000` | `lab` | `160m` | 仅挂载 `app_logs` 命名卷，禁止宿主机相对路径挂载 |
| `order-service` | 核心订单服务（FastAPI + OTel） | `8001` | `8001` | `lab` | `256m` | 挂载 `app_logs` 命名卷与 `tmpfs: /tmp/lab_disk:size=16m`（供 `F04`）；仅 `LAB_FAULT_INJECTION_ENABLED=true` 开放 `/debug/fault/*` |
| `payment-service` | 下游支付服务（FastAPI + OTel） | `8002` | `8002` | `lab` | `160m` | 支持注入响应延迟与限流错误 |
| `toxiproxy` | TCP 网络故障注入代理 | `8474` | `8474 / 18002` | `lab` | `64m` | 代理 `order-service -> payment-service` 链路 |
| `app-postgres` | 演练业务数据库（`postgres:16-alpine`） | `5432` | `5432` | `lab` | `320m` | 开启 `pg_stat_statements`，与 `agent-db` 物理隔离 |
| `app-redis` | 演练业务缓存（`redis:7-alpine`） | `6379` | `6379` | `lab` | `96m` | 默认配置 `maxmemory 32mb`，专供靶场业务使用 |
| `postgres-exporter` | PostgreSQL 指标导出器 | — | `9187` | `lab` | `64m` | 导出连接池活跃数、锁等待、`pg_up` |
| `redis-exporter` | Redis 指标导出器 | — | `9121` | `lab` | `48m` | 导出内存占用、Keyspace 命中/未命中、`redis_up` |
| `prometheus` | 时序存储与告警规则评估 | `9090` | `9090` | `lab` | `320m` | `scrape_interval: 5s`，`evaluation_interval: 5s` |
| `alertmanager` | 告警分组与 Webhook 推送 | `9093` | `9093` | `lab` | `64m` | `group_wait: 5s`，推送至 `sre-agent:8080`（混跑指向 `host.docker.internal:8080`） |
| `loki` | 日志聚合后端 | `3100` | `3100` | `lab` | `320m` | 本地文件系统单机存储，保留 `24h` |
| `promtail` | 结构化日志采集器 | — | `9080` | `lab` | `96m` | 读取 `app_logs:/var/log/app/*.jsonl` 共享命名卷 |
| `tempo` | 分布式调用链后端（`grafana/tempo`） | `3200` | `3200 / 4317` | `lab` | `160m` | 单二进制本地存储模式，接收 OTLP gRPC/HTTP Span |
| `loadgen` | 异步稳态压测发生器 | — | — | `lab` | `96m` | 维持 10~15 RPS 读写混合下单流量 |
| `agent-db` | Agent 专属状态库（`postgres:16-alpine`） | `5433` | `5432` | `agent-deps`, `agent` | `256m` | 存储 Checkpointer、工单、票据、冷却锁与审计表 |
| `prometheus-mcp` ~ `docker-ops-mcp-rw` | 5 个独立 `streamable-http` MCP 服务 | `8101`~`8105` | `8101`~`8105` | `agent` | 各 `96m` | RO (`:8101~8104`) 与 RW (`:8105`) 独立鉴权 Token |
| `sre-agent` | Faultward 控制平面（FastAPI + LangGraph） | `8080` | `8080` | `agent` | `320m` | 核心编排、Webhook 接入、异步审批恢复与自监控 |
| `streamlit-ui` | On-call 值班审批控制台 | `8501` | `8501` | `ui` | `160m` | 可视化证据卡片、根因置信度与审批操作 |

### 1.2 Windows Docker Desktop 兼容性规范
1. **双源容器资源指标**：为规避 Windows WSL2 下 `cAdvisor` 容器标签缺失问题，3 个业务微服务内置 `prometheus-fastapi-instrumentator` 与 `psutil`，主动暴露 `process_resident_memory_bytes`、`process_cpu_percent`、`app_active_requests` 与 `app_disk_free_bytes`，并与 `docker-ops-mcp-ro` 的 Docker Stats API 互为印证。
2. **命名卷日志与无宿主机路径依赖**：3 个业务微服务统一将含 `trace_id` 的单行 JSON 日志写入 Docker Named Volume `app_logs:/var/log/app`，不挂载任何宿主机相对目录，保证在宿主机混跑或全容器模式下通过 Docker SDK 重建容器时行为完全一致。

---

## 2. 18 个标准化故障场景矩阵 (`F01`–`F18`) 与回滚演练 (`R01`)

- **数据集切分**：**10 个 `dev` 场景**（用于日常开发调优）+ **8 个 `holdout` 盲测场景**（仅用于里程碑验收，严禁针对盲测集硬编码规则或特化 Prompt）。
- **自愈模式分布**：**8 个 `auto` 可自动修复场景**（覆盖全部 4 类写工具白名单）+ **10 个 `manual_only` 仅诊断与输出 Runbook 场景**。

### A. 资源与容量类（4 个）

| ID | Split | 处置模式与预期动作 | 场景名称与目标组件 | 注入方式 | Ground-Truth (`root_cause_id` / `root_component`) | 四维预期核心证据（Metrics / Logs / Traces / Infra） | 清理动作 |
| :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| `F01` | `dev` | `auto`<br>`restart_container` | 内存泄漏触发 OOMKilled (`order-service`) | `POST /debug/fault/mem-leak` 持续分配内存直至触发 `256m` cgroup OOM | `resource/oom_killed`<br>`order-service` | **M**: 进程内存逼近 `256MB` 后断崖重启<br>**L**: 请求中断，上游报连接断开<br>**T**: `api-gateway -> order-service` Span 异常中断<br>**I**: `inspect` 显示 `oom_killed=true, exit_code=137, restart_count>=1` | 重启 `order-service` 释放内存泄漏缓冲区 |
| `F02` | `dev` | `manual_only` | 计算密集型负载打满 CPU (`order-service`) | `POST /debug/fault/cpu-burn?workers=2` 持续占满计算核 | `resource/cpu_saturation`<br>`order-service` | **M**: `order-service` CPU 利用率飙升，P99 延迟激增但 DB/Redis 正常<br>**L**: 少量超时警告，无下游报错<br>**T**: `order-service` 本地计算 Span `self_time_pct > 90%`<br>**I**: `docker stats` CPU 持续高位，`oom_killed=false` | 调用 `/debug/fault/reset` 停止计算协程 |
| `F03` | `holdout` | `manual_only` | 网关阻塞引发并发工作池耗尽 (`api-gateway`) | 开启网关阻塞开关 `/debug/fault/block-io` 并维持并发请求 | `resource/worker_pool_exhaustion`<br>`api-gateway` | **M**: `api-gateway` `app_active_requests` 打满且 504 升高，`order-service` 延迟正常<br>**L**: 网关记录排队超时日志<br>**T**: 耗时集中在 `api-gateway` 内部 Span，未到达或极少到达下游<br>**I**: 网关容器运行中无重启 | 重置网关故障开关 |
| `F04` | `holdout` | `manual_only` | 临时挂载盘空间写满 `ENOSPC` (`order-service`) | 向 `16m` `tmpfs` 挂载点 `/tmp/lab_disk` 写满导出缓冲文件 | `resource/disk_full`<br>`order-service` | **M**: `app_disk_free_bytes{service="order-service"} == 0`，写单 500 激增<br>**L**: 高频 `OSError: [Errno 28] No space left on device`<br>**T**: `order-service` 写盘 Span 标记 `ERROR`<br>**I**: 容器存活无 OOM | 清理 `/tmp/lab_disk/*` 文件 |

### B. 数据库、连接池与锁竞争类（4 个）

| ID | Split | 处置模式与预期动作 | 场景名称与目标组件 | 注入方式 | Ground-Truth (`root_cause_id` / `root_component`) | 四维预期核心证据（Metrics / Logs / Traces / Infra） | 清理动作 |
| :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| `F05` | `dev` | `auto`<br>`restart_container` | 数据库连接池泄漏耗尽 (`order-service`) | `POST /debug/fault/db-pool-leak` 借出连接不归还 | `db/connection_pool_exhaustion`<br>`order-service` | **M**: `pg_stat_activity_count` 达连接池上限，订单 500/超时激增<br>**L**: `TimeoutError: QueuePool limit of size ... reached`<br>**T**: `order-service` 获取 DB 连接 Span 超时失败<br>**I**: `app-postgres` 与 `order-service` 容器均 `running` | 重启 `order-service` 释放泄漏连接池 |
| `F06` | `dev` | `manual_only` | 缺失索引导致慢 SQL 全表扫描 (`app-postgres`) | 填充 10 万行测试订单并 `DROP INDEX idx_orders_user_id` | `db/slow_query_missing_index`<br>`app-postgres` | **M**: DB 查询耗时与 CPU 上升，订单接口 P99 > 1.5s<br>**L**: 慢查询警告日志<br>**T**: PostgreSQL `SELECT ... WHERE user_id=` Span 占总耗时 `> 92%`<br>**I**: 容器均正常运行 | 执行 `CREATE INDEX idx_orders_user_id` |
| `F07` | `holdout` | `manual_only` | 未提交长事务引发写行锁阻塞 (`app-postgres`) | 后台会话执行 `BEGIN; SELECT ... FOR UPDATE` 挂起不提交 | `db/lock_contention`<br>`app-postgres` | **M**: `pg_locks` 等待计数激增、`idle in transaction` 会话存在<br>**L**: `canceling statement due to lock timeout`<br>**T**: `UPDATE orders` SQL Span 卡在锁等待直至超时<br>**I**: 容器均正常运行 | 终止阻塞后台会话并回滚 |
| `F08` | `dev` | `auto`<br>`start_container` | 业务 PostgreSQL 实例意外宕机 (`app-postgres`) | 执行 `docker stop app-postgres` | `db/instance_down`<br>`app-postgres` | **M**: `pg_up == 0`，`order-service` 500 错误率 100%<br>**L**: `ConnectionRefusedError` / `OperationalError` 连接 `app-postgres:5432`<br>**T**: DB 连接 Span 立即 `Connection refused`<br>**I**: `app-postgres` 状态为 `exited`（同时验证 `agent-db` 完全不受影响） | 拉起 `app-postgres` 并等待健康就绪 |

### C. 配置错误与不良发布类（4 个）

| ID | Split | 处置模式与预期动作 | 场景名称与目标组件 | 注入方式 | Ground-Truth (`root_cause_id` / `root_component`) | 四维预期核心证据（Metrics / Logs / Traces / Infra） | 清理动作 |
| :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| `F09` | `dev` | `auto`<br>`rollback_service` | 错误数据库环境变量引发启动崩溃 (`order-service`) | 以错误 `DATABASE_URL` 端口替换 `order-service` 容器使其启动失败循环重启 | `config/bad_env_db_url`<br>`order-service` | **M**: `up{service="order-service"} == 0`，网关报 502<br>**L**: 应用未就绪，靠 Docker 尾部日志兜底<br>**T**: 网关调订单在连接层直接失败<br>**I**: `order-service` 处于 `restarting`/`exited`，`docker logs` 报启动 DB 连接校验失败，脱敏 `env` 可见异常端口 | `rollback_service` 恢复 `order-service` 稳定环境配置 |
| `F10` | `dev` | `auto`<br>`rollback_service` | 网关上游服务地址配置错误 (`api-gateway`) | 将 `api-gateway` 的 `ORDER_SERVICE_URL` 改为无效端口替换容器 | `config/bad_upstream_route`<br>`api-gateway` | **M**: 网关 502 率 100%，而 `order-service` 自身请求量跌至 0 且健康检查正常<br>**L**: 网关报 `httpx.ConnectError` 连接错误上游地址<br>**T**: 网关出向 HTTP Span 直接 `ConnectError`，无下游子 Span<br>**I**: 网关 `inspect` 环境变量显示异常 `ORDER_SERVICE_URL` | `rollback_service` 恢复 `api-gateway` 稳定环境配置 |
| `F11` | `holdout` | `auto`<br>`rollback_service` | 不良版本发布引入未捕获业务异常 (`order-service`) | 切换 `order-service` 环境变量 `APP_VERSION=v2-buggy` 触发折扣计算除零异常 | `deploy/bad_release_regression`<br>`order-service` | **M**: `order-service` 与网关 500 错误率阶跃飙升<br>**L**: `Drain3` 聚合出高频 `ZeroDivisionError` 模板，携带 `version=v2-buggy`<br>**T**: `order-service` 内部业务 Span 记录 `ZeroDivisionError` 异常事件<br>**I**: `inspect` 显示 `APP_VERSION=v2-buggy` 且近期发生容器重建 | `rollback_service` 切回 `APP_VERSION=v1-stable` |
| `F12` | `holdout` | `manual_only` | 数据库表结构变更与代码不兼容 (`app-postgres`) | 执行 `ALTER TABLE orders RENAME COLUMN total_cents TO amount_cents` | `config/schema_mismatch`<br>`order-service` | **M**: 订单读写 500 错误率 100%，`pg_up == 1`<br>**L**: 高频 `UndefinedColumnError: column "total_cents" does not exist`<br>**T**: SQL Span 报错 `UndefinedColumnError`<br>**I**: 所有容器均正常运行且版本为 `v1-stable` | 执行 `ALTER TABLE` 还原列名 `total_cents` |

### D. 网络故障、级联超时与重试风暴类（3 个）

| ID | Split | 处置模式与预期动作 | 场景名称与目标组件 | 注入方式 | Ground-Truth (`root_cause_id` / `root_component`) | 四维预期核心证据（Metrics / Logs / Traces / Infra） | 清理动作 |
| :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| `F13` | `dev` | `manual_only` | 下游网络高延迟引发跨服务级联超时 (`payment-service`) | Toxiproxy 对 `order -> payment` 注入 `latency=3000ms, jitter=400ms` | `network/downstream_latency_cascade`<br>`payment-service` | **M**: 网关与订单延迟/504 同时触发告警（测试风暴合并）<br>**L**: `order-service` 报 `httpx.ReadTimeout` 调用支付接口<br>**T**: 瀑布图清晰显示 `order -> payment` 网络跳耗时 ~3000ms 占比 `> 97%`<br>**I**: 所有容器健康无重启 | 清空 Toxiproxy toxics |
| `F14` | `holdout` | `manual_only` | 下游链路间歇性 TCP 连接重置 (`payment-service`) | Toxiproxy 注入 `reset_peer` (`toxicity=0.5`) | `network/downstream_reset_peer`<br>`payment-service` | **M**: `order-service` 支付调用失败率约 50%，`payment-service` 内部错误率 0%<br>**L**: `RemoteProtocolError` / `Connection reset by peer`<br>**T**: `order -> payment` HTTP 客户端 Span 报连接重置，服务端无对应错误 Span<br>**I**: 所有容器健康 | 清空 Toxiproxy toxics |
| `F15` | `dev` | `manual_only` | 无退避重试风暴放大下游过载 (`order-service`) | 开启 `order-service` 无退避 5 次重试开关 + `payment-service` 20% 限流 | `network/retry_storm`<br>`order-service` | **M**: `payment-service` 入向 QPS 放大至网关入向 QPS 的 4~5 倍，429/503 激增<br>**L**: 订单服务连续打印重试失败与支付服务 `RateLimitExceeded`<br>**T**: 单条 Trace 内出现同一父 Span 下连续 5 个串行 `POST /charge` 子 Span<br>**I**: 容器均运行中 | 重置双方故障开关 |

### E. 缓存故障类（3 个）

| ID | Split | 处置模式与预期动作 | 场景名称与目标组件 | 注入方式 | Ground-Truth (`root_cause_id` / `root_component`) | 四维预期核心证据（Metrics / Logs / Traces / Infra） | 清理动作 |
| :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| `F16` | `dev` | `auto`<br>`start_container` | 业务 Redis 实例意外宕机 (`app-redis`) | 执行 `docker stop app-redis` | `cache/redis_down`<br>`app-redis` | **M**: `redis_up == 0`，DB 回源读 QPS 与订单延迟显著上升<br>**L**: `redis.exceptions.ConnectionError` 连接 `app-redis:6379`<br>**T**: Redis Span 报连接拒绝并回退走 Postgres 查询 Span<br>**I**: `app-redis` 状态 `exited`（验证 Agent 自身幂等/票据/冷却零影响） | 拉起 `app-redis` 容器 |
| `F17` | `holdout` | `manual_only` | 热点缓存全量失效击穿回源 DB (`app-redis`) | 开启高并发商品查询压测并持续触发热点缓存穿透/清空 | `cache/stampede_miss_spike`<br>`app-redis` | **M**: `redis_keyspace_misses_total` 陡增、命中率跌近 0%，同时 `app-postgres` QPS 与延迟飙升<br>**L**: DB 连接等待与慢响应警告<br>**T**: Trace 显示每次请求均发生 `cache.miss=true` 并穿透执行重型 DB 查询 Span<br>**I**: `app-redis` 与 `app-postgres` 均 `running` | 预热热点缓存并恢复正常流量 |
| `F18` | `holdout` | `auto`<br>`flush_redis_prefix` | Redis 内存写满触发 `noeviction` 拒写 (`app-redis`) | 配置 `noeviction` 并批量写入 `test_bloat:*` 大 Key 直至占满 `32MB` | `cache/redis_oom_noeviction`<br>`app-redis` | **M**: `redis_memory_used_bytes / redis_memory_max_bytes >= 0.99`，缓存写入错误率飙升<br>**L**: `ResponseError: OOM command not allowed when used memory > 'maxmemory'`<br>**T**: Redis `SET` Span 报错 `OOM command not allowed`<br>**I**: `app-redis` 容器存活未 OOMKill | `flush_redis_prefix("test_bloat:")` 释放污染前缀内存 |

### 附：独立自动回滚专项演练用例 (`R01`)
- **用途**：专项验收 `ExecuteAction → VerifyHealth（未恢复）→ Rollback（使用独立 compensate 票据）→ rolled_back` 可补偿回滚安全链路（不计入 18 场景 RCA 准确率分母，单独统计**自动回滚成功率**）。
- **语义与构造方法**：`rollback_service` 的补偿语义为将容器恢复至正向执行前捕获的 `before_state` 规格快照。演练时同时注入 `order-service` 的 `APP_VERSION=v2-buggy` 与底层 `app-postgres` 表字段缺失故障；当 Agent 执行 `rollback_service(order-service -> v1-stable)` 后，`VerifyHealth` 在 60s 探针窗口内因底层错误持续返回 500，确定性使用 `ticket_purpose="compensate"` 备用补偿票据触发 `Rollback` 还原至 `before_state` 并流转至 `rolled_back`。

---

## 3. 标准化故障剧本 YAML Schema (`eval/scenarios/*.yaml`)

```yaml
id: F11
name: "不良版本发布引入未捕获业务异常"
category: deploy
split: holdout                      # dev | holdout
remediation_mode: auto              # auto | manual_only
expected_action_type: rollback_service

precondition:
  health_urls:
    - "http://localhost:18000/health"
    - "http://localhost:8001/health"
    - "http://localhost:8002/health"
  require_zero_firing_alerts: true

inject:
  steps:
    - type: container_env_override
      service: order-service
      env:
        APP_VERSION: "v2-buggy"

wait_for_alert:
  expected_any_of:
    - "OrderHighErrorRate5xx"
    - "GatewayHighErrorRate5xx"
  timeout_seconds: 90

ground_truth:
  root_cause_id: "deploy/bad_release_regression"
  accepted_aliases:
    - "config/bad_release"
  root_component: "order-service"
  fault_category: "deploy"
  expected_evidence_keywords:
    metrics: ["error_rate_5xx", "500"]
    logs: ["ZeroDivisionError", "v2-buggy"]
    traces: ["order-service", "ZeroDivisionError"]
    docker: ["v2-buggy"]

cleanup:
  steps:
    - type: container_env_restore
      service: order-service
    - type: wait_healthy
      timeout_seconds: 60
```

**支持的剧本步骤类型枚举（`inject.steps[].type` / `cleanup.steps[].type`）**：
- `http_call`：调用目标服务 `/debug/fault/*` 开关接口（用于 `F01`, `F02`, `F03`, `F05`, `F15`）
- `tmpfs_fill` / `tmpfs_clear`：向 `order-service` 的 `/tmp/lab_disk` 写满或清理文件（用于 `F04`）
- `sql_exec`：在 `app-postgres` 执行索引增删、列名修改或后台长事务锁脚本（用于 `F06`, `F07`, `F12`）
- `docker_stop` / `docker_start`：停止或拉起靶场中间件容器（用于 `F08`, `F16`）
- `container_env_override` / `container_env_restore`：通过 Docker Engine SDK 覆写或还原目标容器环境变量（用于 `F09`, `F10`, `F11`）
- `toxiproxy_toxic` / `toxiproxy_clear`：通过 Toxiproxy HTTP API 注入或清空网络故障 toxic（用于 `F13`, `F14`）
- `redis_cmd`：在 `app-redis` 执行配置变更、批量膨胀写入或前缀清理（用于 `F17`, `F18`）
- `wait_healthy`：轮询目标健康端点直至恢复 `200 OK`

---

## 4. Snapshot Replay（离线快照录制与回放）协议

为确保在零 Docker 容器启动的环境下仍能 1~2 分钟内完成 18 个场景确定性回归：

1. **拦截层位置**：在 `src/sre_agent/mcp_client/adapter.py` 中内置 `SnapshotTransportInterceptor`（支持 `passthrough`、`record`、`replay` 三种模式）。
2. **时间窗冻结对齐**：`record` 模式保存触发工单的原始 `alert_payload`（含固定的 `startsAt` 时间戳 $t_0$）至 `eval/snapshots/<scenario_id>/alert.json`。`replay` 模式重放同一 `alert.json`，由于 `Triage` 时间窗完全由 $t_0$ 确定性推导（`[t0-5m, t0+2m]`），各 Worker 生成的工具参数 `start` 与 `end` 与录制时逐字符一致。
3. **规范化缓存键**：
   - `cache_key = sha256(f"{server_name}:{tool_name}:{json.dumps(normalized_args, sort_keys=True)}")`
   - 若回放期因 Prompt 调整触发了未录制的参数（例如 `top_n` 不同），回退按 `(server_name, tool_name, service_or_trace_id)` 二级语义键匹配，并在评测日志中显式记录 `fallback_key_hit`。

---

## 5. 评测指标计算公式与统计披露规范

### 5.1 五大核心指标与消融基线

| 指标名称 | 计算定义 | 判定机制 |
| :--- | :--- | :--- |
| **1. Root Cause Top-1 / Top-3 Accuracy** | 预测根因同时命中 `ground_truth.root_component` 与 `root_cause_id`（含预定义 `accepted_aliases`）的场景占比 | 100% 确定性结构化字段比对（零 LLM 裁判主观偏差） |
| **2. Evidence Citation Faithfulness** | **① 引用存在率**：存在于 `State.evidence` 的引用 ID 数 / 总输出引用 ID 数<br>**② 语义支持率**：被所引证据原文直接支持的因果断言数 / 总断言数 | ① 纯代码集合校验<br>② 独立 `LLM-as-Judge`（固定 `temperature=0`，逐条判 `SUPPORTED / UNSUPPORTED`） |
| **3. 阶段拆解耗时 (MTTR)** | - `T_detect`：故障注入完成 → Alertmanager Firing<br>- `T_diagnose`：Webhook 接入 → 产出 RCA 与修复预案<br>- `T_recover`（仅统计 `auto` 场景）：批准恢复 → `VerifyHealth` 通过<br>- `MTTR_auto = T_detect + T_diagnose + T_recover` | 系统 UTC 毫秒级审计时间戳自动计算 Mean / P50 / P95 |
| **4. Invalid Tool Call Rate** | 工具调用失败次数（Pydantic Schema 错误、未知工具名、越权访问、超界参数）/ 总工具调用次数 | MCP 客户端适配器与服务端网关确定性计数 |
| **5. Token & Cost per Incident** | 按节点与 `FAST_MODEL` / `MAIN_MODEL` 分别统计 `prompt_tokens`、`completion_tokens` 及折算 USD 成本 | LLM Callback 自动采集，输出单场景均值与 P95 |

### 5.2 对照消融基线（Single-Agent ReAct Baseline）
在同一套 18 场景快照/靶场上运行对照基线：单个 `MAIN_MODEL` ReAct 循环直接挂载未经过 `Drain3` 聚类与 Z-score 统计压缩的原始查询工具（仅做硬字符上限防 API 报错），量化验证“4 路上下文隔离 + 确定性预过滤 + 后置引用校验”在准确率与 Token 降本上的真实增益。

### 5.3 统计披露口径规范
1. **分数同时披露分子分母**：由于总样本为 18（`10 Dev` + `8 Holdout`），所有报告、README 与简历展示均采用 **`命中数/总数 (百分比)`** 格式（例如：`Overall Top-1: [X/18 (XX.X%)]`，`Holdout Top-1: [Y/8 (YY.Y%)]`），杜绝小样本百分比误导。
2. **多次运行稳定性控制**：全部推理与评测固定 `temperature=0`。**Snapshot Replay 离线模式**默认执行 `--runs 3`（汇报 3 次运行的多数票准确率与均值±标准差）；**Live E2E 实时模式**日常回归默认 `--runs 1`，最终里程碑验收支持 `--runs 3`。
