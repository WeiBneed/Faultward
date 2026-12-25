# AGENTS.md — Faultward 项目级 AI 开发规范

本文件为 Antigravity 及所有 AI 编码助手在 `Faultward` 仓库中的**最高工程行为准则**。在编写或修改任何代码、配置与测试前，必须严格遵守以下架构边界、运行时安全不变量与质量标准。

---

## 1. 核心架构边界（严禁破坏）

1. **控制面形态**：`src/sre_agent/` 为**模块化单体**（FastAPI + LangGraph），禁止无故拆分为多个业务微服务。
2. **故障域物理隔离**：
   - Agent 控制面的所有状态（LangGraph Checkpointer、工单、告警幂等去重、一次性审批票据、10 分钟服务冷却锁、审计日志）**必须且只能**存储在独立的 `agent-db`（PostgreSQL `:5433`）。
   - **严禁**让 Agent 控制面或安全层依赖靶场的 `app-postgres` (`:5432`) 或 `app-redis` (`:6379`)，确保靶场数据库或缓存宕机/满载时 Agent 100% 正常运转。
3. **MCP 权限硬隔离**：
   - 5 个 MCP Server 均基于官方 MCP Python SDK（`FastMCP`）以独立 **`streamable-http`** 服务运行，并在 ASGI 层强制执行 Fail-Closed Bearer Token 鉴权（只读服务 `:8101`~`:8104` 使用 `MCP_RO_TOKEN`，写服务 `:8105` 使用独立的 `MCP_RW_TOKEN`）。
   - 诊断侧 4 个只读 Worker（Metrics / Logs / Traces / Infra）**物理上只能连接只读 MCP（`:8101`~`:8104`）**，严禁向 LLM 暴露任何写工具 Schema。
   - 写操作（`docker-ops-mcp-rw :8105`）**只能由确定性 Python 代码**在人工审批通过并完成 `PreCheck` 后，携带一次性 HMAC `approval_ticket` 调用。
4. **靶场解耦与容器挂载规范**：
   - `lab/` 仅作为模拟演练与评测靶场，通过 Docker Compose `--profile lab` 按需启停；生产部署模式（`--profile agent`）不得依赖 `lab/` 内部代码。
   - 靶场 3 个目标业务微服务（`api-gateway`、`order-service`、`payment-service`）**严禁使用宿主机相对路径 Bind Mount**，日志共享统一使用 Docker Named Volume（`app_logs:/var/log/app`），以兼容 Windows Docker Desktop 下通过 `docker.sock` 执行容器级重建。

---

## 2. 状态机安全与防幻觉铁律

1. **证据绑定、去重合并与诚实拒答**：
   - `IncidentState.evidence` 必须使用按 `evidence_id` 幂等去重的自定义 Reducer，防止单次补采或节点重入产生重复证据。
   - `CausalVerify` 输出的每条根因假设必须引用真实存在于 `State.evidence` 中的 `evidence_id`；后置校验器必须剔除任何虚构 ID，并在有效假设为空或 `Top-1 confidence < 0.45` 时强制路由至 `insufficient_evidence` 诚实拒答。
2. **无状态预过滤与确定性预算估算**：
   - `loki-mcp` 每次查询必须初始化**全新的无状态 `Drain3` 实例**，严禁跨请求共享内存聚类树，确保多场景连续评测与离线回放零状态污染。
   - 所有原始日志与容器环境变量在离开 MCP 前必须完成敏感信息脱敏（`PASSWORD`/`TOKEN`/`KEY`/`Bearer`/`postgres://`）。
   - 统一使用 `tiktoken` (`cl100k_base`) 作为确定性 Token 预算估算器，进入 `CausalVerify` 的聚合总证据包必须硬截断在 **≤ 4,500 估算 tokens**。
3. **LangGraph `interrupt()` 幂等与崩溃恢复禁区**：
   - `HITL_Approval` 节点中 `interrupt()` 调用之前**严禁放置任何非幂等副作用**（禁止在节点内签发票据、写审计计数或发外部通知）。
   - `POST /api/v1/incidents/{id}/approve` 必须在返回 HTTP `202 Accepted` **之前**，在单一数据库事务内同步完成冷却期检查、`status='awaiting_approval' -> 'executing'` 原子 CAS 抢锁与 `approval_tickets` 落库（对 `is_compensatable=True` 动作同时签发绑定 `before_state` 的 `ticket_purpose='compensate'` 备用票据），随后异步调度 `Command(resume=...)`；`POST /api/v1/incidents/{id}/reject` 必须同步执行 CAS 并调度 `Command(resume={"approved": False})` 收敛 Checkpoint。
   - 服务启动崩溃恢复扫描**仅允许对纯只读阶段**（`triaging`、`investigating`、`verifying`）自动调用 `ainvoke(None)` 续跑；对中断在写边界 **`executing`** 的工单**严禁自动重跑写节点**，必须安全流转至 `escalated` 交人工复核。后台定时协程每 60s 将已过 `expires_at` 的 `awaiting_approval` 工单回收置为 `escalated`。
4. **受控自愈纵深护栏**：
   - `manual_only` 类根因或命中 10 分钟冷却期的工单直接流转至 `manual_required` 终态并输出人工 Runbook，不进入写操作审批挂起。
   - 写工具执行前强制校验：`MCP_RW_TOKEN` + HMAC 签名（`hmac.compare_digest`）+ `params_hash`（不含 `ticket` 与 `dry_run`）+ 10m TTL + `agent-db` 原子防重放消费 + 10m 服务冷却锁二次核验（仅允许由服务端验签的 `ticket_purpose='compensate'` 跳过冷却锁，禁止信任调用方布尔参数）+ `ALLOWED_WRITE_TARGETS` 白名单（严禁触碰 `agent-db`、`sre-agent` 及监控栈）。
   - 实际调用写工具前必须执行 **PreCheck**（若故障已在外部或自行恢复，跳过写操作并结案为 `resolved_externally`）。
   - 仅对**支持补偿的操作**（`is_compensatable=True`，如 `rollback_service`）执行健康探针失败后的自动回滚（`rolled_back`）；不可补偿操作失败直接置为 `escalated`。
   - `rollback_service` 通过 Docker Engine SDK 读取目标容器既有 Compose 网络、标签与命名卷，按白名单 `stable_spec` 在原网络内原子替换容器，禁止裸建脱离 Compose 网络的孤儿容器。

---

## 3. 编码、测试与数据诚信规范

- **Python 版本与工具链**：Python 3.11+、全异步 I/O（`async/await` + `httpx.AsyncClient` + `psycopg_pool.AsyncConnectionPool`）、Pydantic v2 强类型 Schema、`ruff` 静态检查与格式化、`pytest` + `pytest-asyncio` 自动化测试；**所有代码注释与文档字符串（docstring）统一使用中文**。
- **配置管理**：所有密钥、URL、模型名称（`FAST_MODEL` / `MAIN_MODEL`）统一通过 `pydantic-settings` 从 `.env` 加载；所有鉴权模块严格执行 **Fail-Closed**（未配置密钥直接拒绝请求）。
- **测试准入要求**：按 `docs/tasks.md` 原子任务推进，每完成一个子任务必须运行其对应的验收测试命令并通过；评测与 `LLM-as-Judge` 统一固定 `temperature=0`。
- **Git 提交规范（Conventional Commits）**：
  - 严格遵循 **1 个原子任务 = 1 次原子 Commit**，每次提交前必须确保对应验收测试与 `ruff check` 全部通过。
  - 提交信息统一格式：`<type>(<scope>): <concise description> [T<x.y>]`（`type` 限 `docs`/`chore`/`feat`/`fix`/`test`/`refactor`/`eval`）。
  - 每完成一个 Milestone 在 `main` 分支打语义化标签：`v0.1.0-m0`、`v0.2.0-m1`、`v0.3.0-m2`、`v0.4.0-m3`、`v1.0.0`。
  - 严禁将 `.env`、真实密钥、虚拟环境或临时缓存提交至 Git 历史。
- **数据诚信红线**：
  - 严禁在文档、代码注释或 `README.md` 中编造任何未经 `eval/runner.py` 实测的准确率、耗时或成本数字；未实测项一律保留 `[待填实测值]` 占位。
  - 所有准确率指标统一按 **`命中数/总数 (百分比)`**（如 `X/18 (XX.X%)`、`Holdout: Y/8 (YY.Y%)`）格式披露；严禁针对 `holdout` 盲测集硬编码特化规则。

---

## 4. 权威设计文档索引

开发任一模块前，请查阅 `docs/` 目录下的对应规格契约：
- 产品需求与 12 状态定义：[docs/PRD.md](docs/PRD.md)
- 系统架构、State 定义与预过滤算法：[docs/architecture.md](docs/architecture.md)
- 数据库 DDL 与关键原子事务 SQL：[docs/database_design.md](docs/database_design.md)
- REST API 与 5 个 MCP 工具 JSON Schema：[docs/api_design.md](docs/api_design.md)
- 演练靶场、18 场景矩阵与双模评测协议：[docs/lab_and_eval.md](docs/lab_and_eval.md)
- 26 项原子研发任务与验收清单：[docs/tasks.md](docs/tasks.md)
