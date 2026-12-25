# Faultward — 原子化研发任务拆解与验收清单 (WBS)

> **拆解准则**：按自底向上工程依赖将系统拆解为 **5 个里程碑、共 26 个可独立验收的原子任务**。每个任务均明确规定**前置依赖**、**交付文件路径**与**独立验收命令**，做到“完成一步、测试一步、闭环一步”。

---

## Milestone 0：工程脚手架、数据库底座与公共安全库

- [x] **T0.0 工程设计文档体系定稿**
  - **交付文件**：`docs/PRD.md`, `docs/architecture.md`, `docs/database_design.md`, `docs/api_design.md`, `docs/lab_and_eval.md`, `docs/tasks.md`, `AGENTS.md`, `README.md`
  - **验收标准**：全部架构边界、12 状态枚举、SQL DDL、MCP Schema 与 18 场景矩阵跨文档一致。

- [x] **T0.1 Python 工程打包、配置中心与目录骨架初始化**
  - **前置依赖**：`T0.0`
  - **交付文件**：`pyproject.toml`, `.env.example`, `src/sre_agent/__init__.py`, `src/sre_agent/config.py`, `tests/test_config.py`
  - **实现要点**：使用 `pydantic-settings` 强类型加载所有环境变量（模型配置、DB DSN、5 个 MCP URL、RO/RW Token、API Key），校验 Fail-Closed 必填项。
  - **验收命令**：`pytest tests/test_config.py -v && ruff check src tests`

- [x] **T0.2 `agent-db` 容器编排、建表迁移脚本与异步连接池**
  - **前置依赖**：`T0.1`
  - **交付文件**：`docker-compose.yml` (`agent-deps` profile), `migrations/001_init_agent_db.sql`, `src/sre_agent/db/pool.py`, `src/sre_agent/db/migrate.py`, `tests/test_db_init.py`
  - **实现要点**：拉起 `agent-db (:5433)`，执行 5 张业务表（`incidents`, `alert_dedup`, `approval_tickets`, `service_cooldowns`, `audit_logs`）幂等建表与 `CHECK` 约束验证。
  - **验收命令**：`docker compose --profile agent-deps up -d && python -m sre_agent.db.migrate && pytest tests/test_db_init.py -v`

- [x] **T0.3 敏感信息脱敏引擎与 HMAC `approval_ticket` 签发/验签库**
  - **前置依赖**：`T0.1`
  - **交付文件**：`src/sre_agent/security/redaction.py`, `src/sre_agent/security/tickets.py`, `tests/test_security_tickets.py`
  - **实现要点**：实现日志与环境变量正则掩码（`PASSWORD`/`TOKEN`/`KEY`/`Bearer`/`postgres://`）；实现确定性 `params_hash`、`ticket_purpose`（`execute` / `compensate`）与 `hmac.compare_digest` 票据签发、过期与篡改校验。
  - **验收命令**：`pytest tests/test_security_tickets.py -v`

---

## Milestone 1：微服务演练靶场 (`lab/`) 与可观测三大支柱

- [x] **T1.1 靶场微服务公共遥测 SDK（OTel + Prometheus/`psutil` + JSON 日志）**
  - **前置依赖**：`T0.1`
  - **交付文件**：`lab/services/common/telemetry.py`, `tests/test_lab_telemetry.py`
  - **实现要点**：封装 FastAPI 一键挂载函数：自动开启 OpenTelemetry FastAPI/HTTPX/SQLAlchemy/Redis 埋点、暴露 `/metrics`（含 `psutil` 进程内存/CPU、活跃请求数、磁盘剩余空间）及含 `trace_id` 的单行 JSON 文件日志输出。
  - **验收命令**：`pytest tests/test_lab_telemetry.py -v`

- [x] **T1.2 演练靶场 3 个核心交易微服务正常业务链路**
  - **前置依赖**：`T1.1`
  - **交付文件**：`lab/services/api_gateway/app.py`, `lab/services/order_service/app.py`, `lab/services/payment_service/app.py`, `lab/services/Dockerfile`
  - **实现要点**：实现 `POST /orders` 与 `GET /orders`（`api-gateway -> order-service -> payment-service` + `app-postgres` 订单读写 + `app-redis` 热点商品缓存）及各自 `/health` 探针，日志写入命名卷路径 `/var/log/app/<service>.jsonl`。
  - **验收命令**：`ruff check lab/services`

- [x] **T1.3 受控故障注入开关与双版本行为切换 (`v1-stable` / `v2-buggy`)**
  - **前置依赖**：`T1.2`
  - **交付文件**：`lab/services/order_service/faults.py`, `lab/services/api_gateway/faults.py`, `lab/services/payment_service/faults.py`, `tests/test_lab_fault_switches.py`
  - **实现要点**：仅当 `LAB_FAULT_INJECTION_ENABLED=true` 时注册 `/debug/fault/*`（内存泄漏、CPU burn、DB 连接池泄漏、网关阻塞、无退避重试风暴、支付限流及 `/debug/fault/reset`），支持 `APP_VERSION=v2-buggy` 触发除零回归异常。
  - **验收命令**：`pytest tests/test_lab_fault_switches.py -v`

- [x] **T1.4 靶场中间件、Toxiproxy 代理与 `loadgen` 稳态压测器编排**
  - **前置依赖**：`T1.3`
  - **交付文件**：`lab/loadgen/runner.py`, `lab/toxiproxy/init_proxies.py`, `docker-compose.yml` (`lab` 业务与中间件部分)
  - **实现要点**：编排 `app-postgres`（初始化 10 万测试行与索引）、`app-redis`（`maxmemory 32mb`）、`toxiproxy`（监听 `:18002` 转发 `payment-service:8002`）及 10~15 RPS `loadgen`。
  - **验收命令**：`docker compose --profile lab up -d app-postgres app-redis toxiproxy api-gateway order-service payment-service loadgen` 并确认 `http://localhost:18000/health` 返回 `200`。

- [x] **T1.5 可观测三大支柱（Prometheus / Alertmanager / Loki / Tempo）与快速告警规则**
  - **前置依赖**：`T1.4`
  - **交付文件**：`lab/observability/prometheus.yml`, `lab/observability/alerts.yml`, `lab/observability/alertmanager.yml`, `lab/observability/loki-config.yml`, `lab/observability/promtail-config.yml`, `lab/observability/tempo-config.yml`, `docker-compose.yml` (`lab` 可观测部分)
  - **实现要点**：配置 5s 抓取与告警评估周期、覆盖 5 大类故障的 Prometheus Alert Rules、Promtail 采集 `app_logs` 命名卷、Tempo 单二进制 OTLP 接收器与 exporter 容器。
  - **验收命令**：`docker compose --profile lab up -d` 后校验 Prometheus (`:9090/api/v1/targets` 全部 `UP`)、Loki (`:3100/ready`)、Tempo (`:3200/ready`) 均就绪，且容器总内存 `<= 2.5GB`。

- [x] **T1.6 故障注入执行引擎与首批 6 个核心故障冒烟验证**
  - **前置依赖**：`T1.5`
  - **交付文件**：`lab/faults/injector.py`, `eval/scenarios/F01_oom.yaml`, `F05_db_pool.yaml`, `F08_pg_down.yaml`, `F11_bad_release.yaml`, `F13_network_latency.yaml`, `F16_redis_down.yaml`
  - **实现要点**：实现剧本 `inject`、`wait_for_alert`、`cleanup` CLI 执行器，实测注入 60s 内触发告警且 `cleanup` 30s 内完全恢复基线。
  - **验收命令**：`python -m lab.faults.injector --scenario F11 --smoke-test`

---

## Milestone 2：5 个独立 `streamable-http` MCP Server 与预过滤

- [x] **T2.1 MCP HTTP 服务公共基座与 Bearer Token 鉴权中间件**
  - **前置依赖**：`T0.3`
  - **交付文件**：`mcp_servers/common/auth.py`, `mcp_servers/common/server_base.py`, `tests/test_mcp_auth.py`
  - **实现要点**：基于官方 `FastMCP` 封装统一 `streamable-http` 启动器、`/health` 端点与 Fail-Closed `Authorization: Bearer` ASGI 鉴权中间件（区分 `MCP_RO_TOKEN` 与 `MCP_RW_TOKEN`）。
  - **验收命令**：`pytest tests/test_mcp_auth.py -v`

- [x] **T2.2 `prometheus-mcp` (`:8101`, RO) 与除零安全 Z-score 序列压缩器**
  - **前置依赖**：`T2.1`
  - **交付文件**：`mcp_servers/prometheus_mcp/compressor.py`, `mcp_servers/prometheus_mcp/server.py`, `tests/test_prometheus_mcp.py`
  - **实现要点**：实现 `get_service_golden_signals`、`detect_metric_anomalies`、`list_firing_alerts`；处理 $\sigma=0$ 基线除零保护、提取 `first_breach_ts` 并折叠平稳指标，单次返回 `<= 1,000` 估算 tokens。
  - **验收命令**：`pytest tests/test_prometheus_mcp.py -v`

- [x] **T2.3 `loki-mcp` (`:8102`, RO) 与无状态 `Drain3` 日志模板聚类器**
  - **前置依赖**：`T2.1`
  - **交付文件**：`mcp_servers/loki_mcp/clustering.py`, `mcp_servers/loki_mcp/server.py`, `tests/test_loki_mcp.py`
  - **实现要点**：实现 `get_error_log_clusters` 与 `search_logs_by_trace`；每次调用独立初始化内存 `Drain3` 实例（验证跨次调用零状态残留）、前置脱敏、Traceback 折叠与 `<= 1,800` tokens 预算截断。
  - **验收命令**：`pytest tests/test_loki_mcp.py -v`

- [x] **T2.4 `tempo-mcp` (`:8103`, RO) 与 Span 独占耗时瀑布摘要器**
  - **前置依赖**：`T2.1`
  - **交付文件**：`mcp_servers/tempo_mcp/waterfall.py`, `mcp_servers/tempo_mcp/server.py`, `tests/test_tempo_mcp.py`
  - **实现要点**：实现 `find_slow_or_error_traces` 与 `get_trace_waterfall`，计算父子 Span `self_time_ms` 与 `bottleneck_service`，剥离冗余标签控制在 `<= 1,000` tokens。
  - **验收命令**：`pytest tests/test_tempo_mcp.py -v`

- [x] **T2.5 `docker-ops-mcp-ro` (`:8104`, RO) 只读容器诊断服务**
  - **前置依赖**：`T2.1`
  - **交付文件**：`mcp_servers/docker_ops_mcp/server_ro.py`, `tests/test_docker_mcp_ro.py`
  - **实现要点**：基于 Docker SDK 实现 `list_lab_containers`、`inspect_container`（环境变量强制脱敏）、`get_container_stats`、`get_container_logs_tail`，物理上不包含任何写函数定义。
  - **验收命令**：`pytest tests/test_docker_mcp_ro.py -v`

- [x] **T2.6 `docker-ops-mcp-rw` (`:8105`, RW) 受控写服务、原子防重放与无路径依赖回滚**
  - **前置依赖**：`T0.2`, `T0.3`, `T2.1`
  - **交付文件**：`mcp_servers/docker_ops_mcp/guard.py`, `mcp_servers/docker_ops_mcp/operator.py`, `mcp_servers/docker_ops_mcp/server_rw.py`, `tests/test_docker_mcp_rw_guard.py`
  - **实现要点**：实现独立 `MCP_RW_TOKEN` 鉴权 + HMAC 票据验签 + `agent-db` 原子防重放消费与条件原子 `UPSERT` 10m 冷却锁（仅 `ticket_purpose='compensate'` 跳过）+ `ALLOWED_WRITE_TARGETS` 白名单 + `flush_redis_prefix` 非空前缀护栏 + 基于 Docker SDK 保留原 Compose 网络与命名卷的 `rollback_service`（支持 `"previous"` 快照还原）。
  - **验收命令**：`pytest tests/test_docker_mcp_rw_guard.py -v`

---

## Milestone 3：控制面、LangGraph 状态机与 Streamlit 审批台

- [x] **T3.1 核心 State 模型、幂等去重 Reducer、`cl100k_base` 预算器与 `IncidentRepository`**
  - **前置依赖**：`T0.2`
  - **交付文件**：`src/sre_agent/graph/state.py`, `src/sre_agent/graph/budget.py`, `src/sre_agent/db/incidents_repo.py`, `tests/test_state_and_repo.py`
  - **实现要点**：实现 12 状态枚举、`merge_evidence_dedup` 去重 Reducer、`tiktoken` 4,500 tokens 预算截断器，以及数据库双状态同步、2m 风暴聚合、审批原子 CAS 事务封装。
  - **验收命令**：`pytest tests/test_state_and_repo.py -v`

- [x] **T3.2 MCP 客户端连接池、工具适配器与 Snapshot 录制/回放拦截器**
  - **前置依赖**：`T2.2`~`T2.6`, `T3.1`
  - **交付文件**：`src/sre_agent/mcp_client/registry.py`, `src/sre_agent/mcp_client/adapter.py`, `src/sre_agent/observability/llm_usage.py`, `tests/test_mcp_adapter_snapshot.py`
  - **实现要点**：严格将 4 个只读 MCP 映射至各只读 Worker，将 RW MCP 仅供确定性执行模块调用；内置 `passthrough | record | replay` 快照拦截器与非法工具调用/Token 成本统计器。
  - **验收命令**：`pytest tests/test_mcp_adapter_snapshot.py -v`

- [x] **T3.3 `Triage` 分诊节点与 4 路上下文隔离只读 Worker (`Send` 并行扇出)**
  - **前置依赖**：`T3.2`
  - **交付文件**：`src/sre_agent/graph/nodes/triage.py`, `src/sre_agent/graph/nodes/workers.py`, `tests/test_graph_workers.py`
  - **实现要点**：锚定故障窗与基线窗；基于 `FAST_MODEL` 实现 `MetricsWorker`、`LogsWorker`、`TracesWorker`、`InfraWorker`（各自最多 3 轮工具调用、超时 20s，单路异常隔离不崩主图）。
  - **验收命令**：`pytest tests/test_graph_workers.py -v`

- [x] **T3.4 `DeterministicGate`、`CausalVerify` 后置硬校验器与 `RemediationPlan` 分流节点**
  - **前置依赖**：`T3.3`
  - **交付文件**：`src/sre_agent/graph/nodes/deterministic_gate.py`, `src/sre_agent/graph/nodes/causal_verify.py`, `src/sre_agent/graph/nodes/remediation_plan.py`, `tests/test_causal_verify_and_plan.py`
  - **实现要点**：实现单次缺失维度补采与 `InsufficientEvidence` 门控；实现 `cited_evidence_ids` 存在性硬剔除、时序倒置 `0.8x` 软惩罚、`< 0.45` 拒答阈值；实现动作白名单映射、冷却期检查及 `auto` (`awaiting_approval`) vs `manual_only` (`manual_required`) 分流。
  - **验收命令**：`pytest tests/test_causal_verify_and_plan.py -v`

- [x] **T3.5 零副作用 `HITL_Approval` 节点与 `PreCheck → Execute → VerifyHealth → Rollback` 闭环**
  - **前置依赖**：`T2.6`, `T3.4`
  - **交付文件**：`src/sre_agent/graph/nodes/hitl_approval.py`, `src/sre_agent/graph/nodes/execute_verify.py`, `src/sre_agent/graph/builder.py`, `tests/test_graph_hitl_and_rollback.py`
  - **实现要点**：接入 `AsyncPostgresSaver`；确保 `interrupt()` 前零非幂等副作用；实现执行前 `PreCheck`（已恢复则走 `resolved_externally`）、60s 连续 3 次健康探针及可补偿失败自动 `Rollback` (`rolled_back`) / 不可补偿直接 `escalated`。
  - **验收命令**：`pytest tests/test_graph_hitl_and_rollback.py -v`

- [ ] **T3.6 FastAPI 控制面服务 (`:8080`)、异步审批恢复与启动崩溃恢复协调器**
  - **前置依赖**：`T3.5`
  - **交付文件**：`src/sre_agent/api/security.py`, `src/sre_agent/api/recovery.py`, `src/sre_agent/api/routes/webhooks.py`, `src/sre_agent/api/routes/incidents.py`, `src/sre_agent/api/routes/health.py`, `src/sre_agent/api/main.py`, `tests/test_api_control_plane.py`
  - **实现要点**：实现 Fail-Closed 鉴权、Webhook `resolved` 幂等扣减与 2m 风暴聚合、`/approve` 同步 CAS 抢锁签票据后返 `202` 异步恢复、`/reject` 原子 CAS 与 Checkpoint 收敛、启动期只读态续跑与 `executing` 中断安全升级 `escalated`、60s 审批超期回收协程以及 `/metrics` 指标暴露。
  - **验收命令**：`pytest tests/test_api_control_plane.py -v`

- [ ] **T3.7 Streamlit 值班审批控制台 (`:8501`) 与跨进程重启/自动回滚端到端联调**
  - **前置依赖**：`T1.6`, `T3.6`
  - **交付文件**：`ui/app.py`, `docker-compose.yml` (`agent` 与 `ui` profiles 完整补齐), `eval/scenarios/R01_rollback_drill.yaml`, `tests/test_e2e_restart_resume.py`
  - **实现要点**：实现工单状态栏、4 路证据卡片、Top-3 假设与置信度展示、【批准执行】/【拒绝】按钮与实时状态轮询；实测审批挂起期重启 FastAPI 后无缝恢复，以及 `R01` 验证失败自动回滚。
  - **验收命令**：`pytest tests/test_e2e_restart_resume.py -v`

---

## Milestone 4：18 场景全量评测套件、消融对比与交付打磨

- [ ] **T4.1 补齐全部 18 个标准化故障剧本 (`10 Dev` + `8 Holdout`)**
  - **前置依赖**：`T1.6`
  - **交付文件**：`eval/scenarios/F01_*.yaml` ~ `eval/scenarios/F18_*.yaml`, `tests/test_scenario_schemas.py`
  - **实现要点**：完成全部 18 个 YAML 剧本定义并通过 Schema 校验与逐个注入/清理可复现验证。
  - **验收命令**：`pytest tests/test_scenario_schemas.py -v`

- [ ] **T4.2 单 Agent ReAct 无预过滤对照基线与 5 维评测指标计算器**
  - **前置依赖**：`T3.6`
  - **交付文件**：`eval/baseline_react.py`, `eval/metrics.py`, `eval/judge.py`, `tests/test_eval_metrics.py`
  - **实现要点**：实现无预过滤单 Agent 基线；实现结构化 Top-1/Top-3 匹配、证据引用存在率、`temperature=0` `LLM-as-Judge` 语义支持率、拆解 MTTR、非法工具率与 Token 账单统计器（统一 `X/Y (XX.X%)` 格式）。
  - **验收命令**：`pytest tests/test_eval_metrics.py -v`

- [ ] **T4.3 双模自动化评测运行器 (`eval/runner.py`) 与全量评测执行**
  - **前置依赖**：`T3.7`, `T4.1`, `T4.2`
  - **交付文件**：`eval/runner.py`, `eval/snapshots/`（录制产物）, `eval/reports/`（实测报告产物）
  - **实现要点**：打通 `--mode live`（实时注入、自动录制快照、可选自动批准低危自愈测 `T_recover`、环境清理冷却）与 `--mode replay`（默认 `--runs 3` 离线多数票与方差统计），产出 `summary.json`、`per_scenario.jsonl` 与 `report.md`。
  - **验收命令**：`python -m eval.runner --mode replay --dataset eval/snapshots --runs 3 --output eval/reports/replay_verify`

- [ ] **T4.4 Dev 集定向误差迭代、Holdout 盲测封版与 README 实测数据回填**
  - **前置依赖**：`T4.3`
  - **交付文件**：`README.md`（回填真实评测报告数值与命令追踪路径）
  - **实现要点**：仅基于 `dev` 10 个场景的失败分类做定向修复，锁定代码后执行完整 `dev + holdout` 最终评测与基线消融对比，将 100% 可追溯至 `eval/reports/` 的真实指标回填至 `README.md`。
  - **验收标准**：所有展示数字与 `eval/reports/` 原始 JSONL 日志逐项一致，零手工编造数据。
