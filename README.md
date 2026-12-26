# Faultward — 证据驱动型 SRE 根因分析与受控自愈多 Agent 系统

> **Faultward**（Fault + Guard）是一个面向容器化微服务运行态告警排障场景的 **Evidence-Driven SRE Root Cause Analysis (RCA) & Guarded Self-Healing Agent**。

项目聚焦解决 AI Agent 进入生产运维场景必须跨越的 **4 个核心工程问题**：
1. **能不能正确诊断？** — 基于 LangGraph `Send` 构建 4 路上下文隔离只读 Worker（Metrics / Logs / Traces / Infra），结合除零安全 Z-score 序列压缩与无状态 `Drain3` 日志模板聚类将证据严格控制在 `≤ 4,500` 估算 tokens 内，并通过证据 ID 存在性硬校验与低置信度诚实拒答抑制幻觉。
2. **能不能安全执行？** — 5 个独立 `streamable-http` MCP Server 实施读写物理与 Token 硬隔离；区分可自愈白名单与 `manual_only` 人工分流；写操作强制经过同步原子 CAS 抢锁、HMAC 一次性防重放票据、10 分钟服务冷却锁、执行前现状复核（PreCheck）以及变更后健康探针与可补偿自动回滚。
3. **中断之后能不能恢复？** — 采用与业务环境物理隔离的独立 `agent-db`（PostgreSQL 16 + `AsyncPostgresSaver`），实现零副作用 `interrupt()` 审批持久化挂起、跨进程重启无缝续跑，以及区分只读诊断续跑与写边界安全升级的启动恢复协调器。
4. **如何证明它确实有效？** — 内置零 Kubernetes 开销的单机微服务全链路可观测靶场（OpenTelemetry + Prometheus + Loki + Tempo + Toxiproxy），构建覆盖 5 大类故障的 **18 个标准化场景（10 Dev / 8 Holdout 盲测）**，支持 **Live E2E 实时演练** 与 **Snapshot Replay 离线快照回放** 双模消融评测。

---

## 文档导航

完整工程规格说明位于 `docs/` 目录：
- [产品需求文档 (PRD)](docs/PRD.md) — 业务闭环、功能边界与 12 个标准工单状态定义
- [系统架构与状态机设计](docs/architecture.md) — 总体架构图、LangGraph 状态流转、强类型 State Schema、预过滤算法与 ADR
- [数据库设计 (`agent-db`)](docs/database_design.md) — ER 图、完整可执行 SQL DDL、双状态同步与原子事务协议
- [API 与 MCP 工具契约](docs/api_design.md) — FastAPI REST 接口规范、5 个 MCP Server 出入参 JSON Schema 与票据签名算法
- [演练靶场与评测基准规格](docs/lab_and_eval.md) — 容器资源预算、`F01`–`F18` 完整场景矩阵、快照回放协议与 5 维评测指标
- [研发任务拆解与验收清单](docs/tasks.md) — 5 个里程碑、26 个可独立验收的原子研发任务
- [AI 开发行为规范 (AGENTS.md)](AGENTS.md) — 架构边界、安全不变量与编码测试准则

---

## 目录结构

```text
Faultward/
├── AGENTS.md                          # 项目级 AI 开发规范与工程红线
├── README.md                          # 项目总览、环境配置与启动指南
├── pyproject.toml                     # Python 3.11+ 依赖、ruff 与 pytest 配置
├── .env.example                       # 环境变量配置模板
├── docker-compose.yml                 # 多 Profile 容器编排 (lab / agent-deps / agent / ui)
├── docs/                              # 核心工程设计文档体系
├── migrations/                        # agent-db PostgreSQL 初始化与迁移 SQL
├── src/sre_agent/                     # Faultward 核心控制面 (FastAPI + LangGraph)
│   ├── api/                           # Webhook 接入、原子审批 API、启动恢复协调器
│   ├── db/                            # 异步连接池与 IncidentRepository 双状态同步
│   ├── graph/                         # State 模型、去重 Reducer、预算器与各状态节点
│   ├── mcp_client/                    # RO/RW 隔离客户端池与 Snapshot 录制/回放拦截器
│   ├── observability/                 # Token/成本账单与 Prometheus 自监控指标
│   └── security/                      # 敏感信息脱敏与 HMAC 一次性票据签发/校验
├── mcp_servers/                       # 5 个独立官方 FastMCP 服务 (streamable-http)
│   ├── common/                        # Bearer 鉴权 ASGI 中间件与公共服务基座
│   ├── prometheus_mcp/                # :8101 只读指标与 Z-score 突变压缩
│   ├── loki_mcp/                      # :8102 只读日志与无状态 Drain3 模板聚类
│   ├── tempo_mcp/                     # :8103 只读调用链与 Span 独占耗时瀑布摘要
│   └── docker_ops_mcp/                # :8104 只读容器诊断 & :8105 受控写操作执行
├── ui/                                # :8501 Streamlit On-call 值班审批控制台
├── lab/                               # --profile lab 微服务演练靶场与可观测配置
│   ├── services/                      # api-gateway / order-service / payment-service
│   ├── observability/                 # Prometheus / Alertmanager / Loki / Promtail / Tempo
│   ├── loadgen/                       # 10~15 RPS 异步稳态压测器
│   └── faults/                        # 故障剧本注入与清理 CLI
├── eval/                              # 双模自动化评测套件与消融基线
│   ├── scenarios/                     # F01~F18 标准剧本与 R01 回滚专项剧本 (YAML)
│   ├── snapshots/                     # 离线回放冻结遥测快照
│   └── reports/                       # 自动生成的评测报告 (JSON / JSONL / Markdown)
└── tests/                             # 单元测试与端到端集成测试套件
```

---

## 技术栈

- **控制面与状态编排**：Python 3.11+ · FastAPI · LangGraph · PostgreSQL 16 (`AsyncPostgresSaver` & `psycopg` 异步池) · Pydantic v2
- **工具协议与预过滤**：官方 MCP Python SDK (`FastMCP`, `streamable-http`) · `Drain3` · `tiktoken` (`cl100k_base` 预算估算)
- **可观测三大支柱**：Prometheus · Alertmanager · Loki + Promtail · Grafana Tempo (单机模式) · OpenTelemetry
- **交互与演练底座**：Streamlit · Docker Compose v2 (`--profile` 解耦) · Docker Engine SDK · Toxiproxy

---

## 环境要求与快速启动

### 前置依赖
- **Docker Desktop**（启用 Docker Compose v2，建议宿主机空闲可用内存 `≥ 3.5 GB`；所有 PostgreSQL 与 Redis 均在容器内运行，无需在宿主机本地安装数据库服务端）
- **Python 3.11+**（推荐使用 `uv` 管理虚拟环境）
- 兼容 OpenAI 协议的 LLM API Key（支持分别配置 `FAST_MODEL` 与 `MAIN_MODEL`）

### 1. 初始化配置
```powershell
Copy-Item .env.example .env
# 编辑 .env 填入 LLM_API_KEY、FAST_MODEL、MAIN_MODEL、FAULTWARD_API_KEY、MCP_RO_TOKEN、MCP_RW_TOKEN 等配置
```

### 2. 本地开发混跑模式（基础设施跑容器，核心代码本地热重载调试）
```powershell
# 1) 启动演练靶场、可观测底座与 Agent 独立数据库 (agent-db :5433)
#    (注：混跑模式下 alertmanager.yml 将 Webhook 回调指向 http://host.docker.internal:8080/webhooks/alertmanager)
docker compose --profile lab --profile agent-deps up -d

# 2) 执行 agent-db 数据库初始化迁移
python -m sre_agent.db.migrate

# 3) 启动 5 个独立 streamable-http MCP 服务 (:8101 ~ :8105)
#    方式 A（容器运行 MCP，推荐省事）：
docker compose --profile agent up -d prometheus-mcp loki-mcp tempo-mcp docker-ops-mcp-ro docker-ops-mcp-rw
#    方式 B（本地分别启动调试）：
#    python -m mcp_servers.prometheus_mcp.server  # :8101
#    python -m mcp_servers.loki_mcp.server        # :8102
#    python -m mcp_servers.tempo_mcp.server       # :8103
#    python -m mcp_servers.docker_ops_mcp.server_ro  # :8104
#    python -m mcp_servers.docker_ops_mcp.server_rw  # :8105

# 4) 本地启动 FastAPI 控制面 (:8080) 与 Streamlit 审批台 (:8501)
uvicorn sre_agent.api.main:app --reload --port 8080
streamlit run ui/app.py --server.port 8501
```

### 3. 全容器一键演示与生产独立部署模式
```powershell
# 本地全链路一键演示（同时拉起演练靶场 + 5 个 MCP 服务 + 控制面 + 审批台）
docker compose --profile lab --profile agent --profile ui up -d --build

# 生产部署模式（仅拉起 Faultward 控制面、MCP 服务与审批台，不启动 lab 演练靶场）
docker compose --profile agent --profile ui up -d --build
```

### 4. 运行双模自动化评测
```powershell
# Live E2E 实时演练模式（端到端故障注入、诊断、可选低危自愈恢复，并同步录制离线快照）
python -m eval.runner --mode live --scenarios all --runs 1 --output eval/reports/live_latest

# Snapshot Replay 离线快照回放模式（零 Docker 依赖，默认 3 轮统计多数票准确率与波动）
python -m eval.runner --mode replay --dataset eval/snapshots --runs 3 --output eval/reports/replay_latest
```

---

## 评测基准结果（百炼 `qwen4-max` + `qwen4-35b-a3b` 实测）

> 所有量化指标均由 `eval/runner.py` 运行后从 `eval/reports/` 原始日志自动生成，准确率统一按 `命中数/总数 (百分比)` 披露。

| 评测方案 | Overall Top-1 (`N=18`) | Holdout Top-1 (`N=8`) | Overall Top-3 (`N=18`) | 证据引用存在率 | 平均 `T_diagnose` | 非法工具调用率 | 平均 Token / Incident |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 单 Agent ReAct 无预过滤基线（`qwen4-max`） | `0/18 (0.0%)` | `0/8 (0.0%)` | `0/18 (0.0%)` | `0.0%` | `24.86s` | `0/105 (0.0%)` | `3,653.6` |
| **Faultward（`qwen4-max` 快照回放）** | **`18/18 (100.0%)`** | **`8/8 (100.0%)`** | **`18/18 (100.0%)`** | **`100.0%`** | **`9.15s`** | **`0/126 (0.0%)`** | **`2,933.9`** |

### 可追溯实测报告与工程验收记录
- **百炼 `qwen4-max` Faultward 18 场景实测报告**：`python -m eval.runner --mode replay --dataset eval/snapshots --use-llm --runs 1 --output eval/reports/bailian_qwen4_max`（原始日志见 [eval/reports/bailian_qwen4_max/report.md](eval/reports/bailian_qwen4_max/report.md) 与 [summary.json](eval/reports/bailian_qwen4_max/summary.json)；`LLM-as-Judge` 全假设平均语义支持率 `33.33%`，因严格裁判仅认可有直接证据支撑的 Top-1 假设）。
- **单 Agent ReAct 基线 18 场景消融报告**：`python -m eval.runner --mode replay --dataset eval/snapshots --baseline --runs 1 --output eval/reports/baseline_qwen4_max`（原始日志见 [eval/reports/baseline_qwen4_max/report.md](eval/reports/baseline_qwen4_max/report.md) 与 [summary.json](eval/reports/baseline_qwen4_max/summary.json)）。
- **全量自动化测试套件**：`pytest -v` **59/59 (100.0%)** 通过，`ruff check .` 零警告（含 `agent-db` 原子防重放/冷却锁、LangGraph `AsyncPostgresSaver` 跨进程重启恢复、R01 验证失败自动补偿回滚）。
