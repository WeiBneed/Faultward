# Faultward — 系统架构与状态机设计 (Architecture & ADR)

## 1. 总体系统架构

```mermaid
flowchart TB
    USER["值班工程师 (On-call SRE)"] --> UI["Streamlit 值班审批台 :8501"]
    UI -->|"REST API + X-API-Key"| API

    subgraph ControlPlane["Faultward 控制平面 (模块化单体 :8080)"]
        API["FastAPI 网关层\n(/webhooks/alertmanager, /api/v1/incidents/*, /health, /metrics)"]
        REC["启动恢复协调器\n(只读态续跑 / 写中断安全升级)"]
        subgraph LG["LangGraph 状态机 (StateGraph)"]
            TRIAGE["1. Triage\n(时间窗锚定 + 受影响服务识别)"]
            subgraph WORKERS["2. 并行只读取证 (Send API · 上下文隔离 · FAST_MODEL)"]
                WM["Metrics Worker"]
                WL["Logs Worker"]
                WT["Traces Worker"]
                WI["Infra Worker"]
            end
            GATE["3. DeterministicGate\n(证据充分性门控 + Token 预算截断)"]
            VERIFY["4. CausalVerify\n(MAIN_MODEL + 引用ID硬校验 + 时序软评分)"]
            PLAN["5. RemediationPlan\n(动作白名单映射 + 冷却检查 + auto/manual分流)"]
            HITL["6. HITL_Approval\n(零副作用 interrupt() 挂起 · 15m TTL)"]
            EXEC["7. PreCheck → ExecuteAction → VerifyHealth → Rollback\n(纯确定性执行与健康探针闭环)"]
        end
        API --> TRIAGE
        REC -.->|"恢复未完成只读线程"| LG
        TRIAGE --> WM & WL & WT & WI
        WM & WL & WT & WI --> GATE
        GATE --> VERIFY --> PLAN
        PLAN -->|"auto"| HITL --> EXEC
    end

    LLM["外部 LLM 服务\n(FAST_MODEL / MAIN_MODEL)"] <--> LG

    subgraph AgentStorage["Agent 独立持久化层 (物理故障域隔离)"]
        ADB[("agent-db :5433\nPostgreSQL 16\nCheckpointer / 工单 / 票据 / 冷却锁 / 审计")]
    end
    ControlPlane <--> ADB

    subgraph MCP_Layer["官方 MCP SDK 工具服务层 (全 streamable-http 独立进程)"]
        MCP_P["prometheus-mcp :8101\n[READ_ONLY · Z-score压缩]"]
        MCP_L["loki-mcp :8102\n[READ_ONLY · 无状态Drain3]"]
        MCP_T["tempo-mcp :8103\n[READ_ONLY · Span瀑布摘要]"]
        MCP_DRO["docker-ops-mcp-ro :8104\n[READ_ONLY · 脱敏inspect/logs]"]
        MCP_DRW["docker-ops-mcp-rw :8105\n[WRITE_GUARDED · HMAC票据+白名单]"]
    end

    WM -->|"Bearer RO_TOKEN"| MCP_P
    WL -->|"Bearer RO_TOKEN"| MCP_L
    WT -->|"Bearer RO_TOKEN"| MCP_T
    WI -->|"Bearer RO_TOKEN"| MCP_DRO
    EXEC -->|"Bearer RW_TOKEN + approval_ticket"| MCP_DRW
    MCP_DRW <-->|"原子防重放消费 & 冷却锁校验"| ADB

    subgraph Lab["目标业务环境 / 演练靶场 (--profile lab 按需启停)"]
        LOAD["loadgen (10~15 RPS)"] --> GW["api-gateway :18000"]
        GW --> ORD["order-service :8001"]
        ORD --> TP["toxiproxy :8474 / :18002"] --> PAY["payment-service :8002"]
        ORD --> APPDB[("app-postgres :5432")]
        ORD --> APPRD[("app-redis :6379")]

        PROM["Prometheus :9090"] --> AM["Alertmanager :9093"]
        LOKI["Loki :3100"]
        TEMPO["Tempo :3200"]
    end

    AM -->|"Webhook POST (推)"| API
    MCP_P -->|"HTTP GET (拉)"| PROM
    MCP_L -->|"HTTP GET (拉)"| LOKI
    MCP_T -->|"HTTP GET (拉)"| TEMPO
    MCP_DRO & MCP_DRW -->|"Docker Engine SDK"| Lab
```

---

## 2. LangGraph 状态机详细设计

### 2.1 完整状态流转图

```mermaid
stateDiagram-v2
    [*] --> Triage
    Triage --> FanOut_Workers: 锚定故障窗与基线窗

    state FanOut_Workers {
        [*] --> MetricsWorker
        [*] --> LogsWorker
        [*] --> TracesWorker
        [*] --> InfraWorker
        MetricsWorker --> [*]
        LogsWorker --> [*]
        TracesWorker --> [*]
        InfraWorker --> [*]
    }

    FanOut_Workers --> DeterministicGate: 按 evidence_id 去重合并
    DeterministicGate --> FanOut_Workers: 有效维度 < 2 且 retry_count < 1 (单次补采)
    DeterministicGate --> InsufficientEvidence: 补采后有效维度仍 < 2 或有效证据数为 0
    DeterministicGate --> CausalVerify: 有效维度 >= 2 且总证据截断至 <= 4500 tokens

    CausalVerify --> InsufficientEvidence: 剔除伪造引用后有效假设为空 或 Top-1 confidence < 0.45
    CausalVerify --> RemediationPlan: 输出有效 Top-3 根因假设

    RemediationPlan --> ManualRequired: action_type == "manual_only" 或目标服务处于 10m 冷却期
    RemediationPlan --> HITL_Approval: 可自愈白名单动作 (设置 awaiting_approval, TTL=15m)

    HITL_Approval --> PreCheck: Command(resume={approved: true, ticket: ...})
    HITL_Approval --> Rejected: Command(resume={approved: false})
    HITL_Approval --> Escalated: 审批超时过期

    PreCheck --> ResolvedExternally: 告警已恢复且服务健康探针连续通过 (跳过写操作)
    PreCheck --> ExecuteAction: 故障仍存在

    ExecuteAction --> VerifyHealth: 写工具调用成功
    ExecuteAction --> Escalated: 票据/写工具执行异常

    VerifyHealth --> Resolved: 60s 内连续 3 次健康探针与 SLI 达标
    VerifyHealth --> Rollback: 验证未通过 且 is_compensatable == true
    VerifyHealth --> Escalated: 验证未通过 且 is_compensatable == false

    Rollback --> RolledBack: 补偿回滚执行成功
    Rollback --> Escalated: 补偿回滚执行失败

    InsufficientEvidence --> [*]
    ManualRequired --> [*]
    Rejected --> [*]
    ResolvedExternally --> [*]
    Resolved --> [*]
    RolledBack --> [*]
    Escalated --> [*]
```

### 2.2 强类型 State 与数据模型契约（Pydantic v2 + `TypedDict`）

```python
from typing import Annotated, Literal, TypedDict
from pydantic import BaseModel, Field

IncidentStatus = Literal[
    "triaging",
    "investigating",
    "verifying",
    "awaiting_approval",
    "executing",
    "resolved",
    "resolved_externally",
    "manual_required",
    "rolled_back",
    "rejected",
    "insufficient_evidence",
    "escalated",
]

class EvidenceItem(BaseModel):
    evidence_id: str  # 由 Worker Python 代码确定性分配: E-MET-01 / E-LOG-01 / E-TRC-01 / E-DOC-01（严禁 LLM 生成）
    source: Literal["prometheus", "loki", "tempo", "docker"]
    service: str
    time_range: tuple[str, str]          # (start_iso8601, end_iso8601)
    first_breach_ts: str | None = None   # 首次越界时间戳(ISO8601)，用于因果时序评分
    summary: str = Field(max_length=400) # 确定性预过滤后的结构化事实摘要
    raw_ref: str                         # 工具名与规范化参数引用，供审计回放
    anomaly_score: float = Field(default=0.0, ge=0.0, le=1.0)
    structured_data: dict = Field(default_factory=dict)

class RootCauseHypothesis(BaseModel):
    rank: int = Field(ge=1, le=3)
    root_cause_id: str                   # 标准标签，如 "deploy/bad_release_regression"
    service: str
    category: Literal["resource", "db", "config", "deploy", "network", "cache", "unknown"]
    description: str
    confidence: float = Field(ge=0.0, le=1.0)
    cited_evidence_ids: list[str]        # 后置校验器强制保证 100% 存在于 State.evidence
    causal_chain: list[str]

class RemediationPlanModel(BaseModel):
    action_id: str
    action_type: Literal[
        "restart_container",
        "start_container",
        "rollback_service",
        "flush_redis_prefix",
        "manual_only",
    ]
    target_service: str
    params: dict = Field(default_factory=dict)
    risk_level: Literal["low", "medium", "high"]
    is_compensatable: bool               # True 仅当存在确定性逆操作（如 rollback_service）
    rollback_params: dict | None = None
    dry_run_summary: str
    verification_checks: list[str]
    manual_runbook: list[str] = Field(default_factory=list)

def merge_evidence_dedup(
    existing: list[EvidenceItem], incoming: list[EvidenceItem]
) -> list[EvidenceItem]:
    """按 evidence_id 幂等去重合并，防止单次补采或节点重入产生重复证据卡片。"""
    merged: dict[str, EvidenceItem] = {item.evidence_id: item for item in existing}
    for item in incoming:
        merged[item.evidence_id] = item
    return list(merged.values())

def merge_errors_dedup(existing: list[str], incoming: list[str]) -> list[str]:
    seen = list(dict.fromkeys([*existing, *incoming]))
    return seen

class IncidentState(TypedDict):
    incident_id: str
    alert_payload: dict
    affected_services: list[str]
    incident_window: tuple[str, str]     # [t0 - 5m, t0 + 2m]
    baseline_window: tuple[str, str]     # [t0 - 20m, t0 - 5m]
    evidence: Annotated[list[EvidenceItem], merge_evidence_dedup]
    worker_sources_completed: Annotated[list[str], merge_errors_dedup]
    worker_errors: Annotated[list[str], merge_errors_dedup]
    retry_count: int
    hypotheses: list[RootCauseHypothesis]
    remediation_plan: RemediationPlanModel | None
    approval_decision: dict | None       # {"approved": bool, "approver": str, "ticket": dict | None, "comment": str}
    pre_check_result: dict | None
    execution_result: dict | None
    verification_result: dict | None
    rollback_result: dict | None
    status: IncidentStatus
```

### 2.3 核心节点裁决规则与工程约束

1. **`DeterministicGate` 充分性判定与预算截断**：
   - **充分性条件**：`len(worker_sources_completed) >= 2` 且 `len(evidence) >= 1`。不满足且 `retry_count < 1` 时仅对失败/缺失维度发起 1 次补采；仍不满足直接路由至 `InsufficientEvidence`。
   - **确定性预算截断**：使用 `tiktoken` (`cl100k_base`) 作为确定性 Token 预算估算器（预留约 15% 跨模型分词冗余）。单路预算上限：Metrics `1,000` / Logs `1,800` / Traces `1,000` / Infra `700`；进入 `CausalVerify` 前若总证据序列化超过 **`4,500` 估算 tokens**，按 `(anomaly_score DESC, first_breach_ts ASC)` 排序裁剪尾部低分证据。
2. **`CausalVerify` 后置硬校验与时序软评分**：
   - **引用存在性硬校验**：过滤每条假设的 `cited_evidence_ids`，剔除不在 `State.evidence` 中的虚构 ID；若某条假设剔除后 `cited_evidence_ids` 为空，整条假设直接丢弃。
   - **因果时序软评分**：若首推根因服务 $A$ 的最早异常时间 `first_breach_ts(A)` 晚于表象报警服务 $B$ 的最早异常时间超过 `20s`（即 $t_A > t_B + 20\text{s}$），对该假设执行软惩罚 `confidence = round(confidence * 0.8, 3)` 并重新按 `confidence` 排序（不硬性一刀切否决，容忍指标滑动窗口延迟）。
   - **拒答门限**：校验后若有效假设列表为空，或 `Top-1 confidence < 0.45`，强制路由至 `InsufficientEvidence`。
3. **`HITL_Approval` 节点 `interrupt()` 零副作用铁律与双向终态收敛**：
   - LangGraph 在收到 `Command(resume=...)` 恢复执行时，会**从头重新执行 `HITL_Approval` 节点函数代码直至 `interrupt()` 调用点**。
   - 因此，`HITL_Approval` 节点内 `interrupt()` 之前**严禁包含任何非幂等副作用**（禁止在此签发票据、累加计数器或发送外部通知）。`incidents` 表置为 `awaiting_approval`（及 `expires_at = NOW() + 15m`）在 `RemediationPlan` 退出时完成；HMAC `approval_ticket` 统一在 `POST /api/v1/incidents/{id}/approve` 同步原子事务中签发（若 `is_compensatable=True`，同时签发一张仅绑定 `before_state` 还原参数的 `ticket_purpose="compensate"` 备用补偿票据），并通过 `Command(resume=decision)` 注入节点返回值，下游 `PreCheck` 与 `ExecuteAction` 独立成节点。
   - `POST /api/v1/incidents/{id}/reject` 必须同步执行原子 CAS（`awaiting_approval -> rejected`）并调用 `Command(resume={"approved": False})` 推进图抵达终态，防止 Checkpoint 永久停留在 `interrupt`。
4. **进程崩溃启动恢复与审批过期回收机制（Lifecycle Coordinators）**：
   - **启动崩溃恢复**：FastAPI `lifespan` 启动时扫描 `incidents` 表中未处于终态也未挂起在 `awaiting_approval` 的残留工单（停滞时间 `updated_at < NOW() - INTERVAL '60 seconds'`）：
     - **纯只读阶段（`triaging` / `investigating` / `verifying`）**：若创建时间 `< 10 分钟`，从 `AsyncPostgresSaver` 按 `thread_id` 自动调用 `ainvoke(None)` 续跑；若已超 10 分钟则置为 `escalated`。
     - **写执行边界（`executing`）**：由于无法在框架层断定外部容器写操作是否已在崩溃前发生，**严禁对 `executing` 状态自动调用 `ainvoke(None)` 重跑写节点**，一律安全置为 `escalated`（记录审计事件 `interrupted_during_execution`）交由人工复核。
   - **审批超期回收**：`lifespan` 后台协程每 60 秒扫描一次 `status='awaiting_approval' AND expires_at < NOW()` 的工单，原子置为 `escalated`（记录 `approval_expired` 审计事件），避免出现永久挂起的僵尸工单。
   - 进程内维护 `active_threads: set[str]`，防止运行中后台任务与恢复扫描并发执行同一 `thread_id`。

---

## 3. 工具侧确定性预过滤算法规格

1. **Prometheus 时序 Z-score 压缩 (`prometheus-mcp`)**：
   - 对比基线窗 $[t_0-20\text{m}, t_0-5\text{m}]$（均值 $\mu$、标准差 $\sigma$）与故障窗 $[t_0-5\text{m}, t_0+2\text{m}]$（均值 $\mu_{\text{inc}}$、峰值 $v_{\text{peak}}$）：
   - **除零保护公式**：当 $\sigma > 10^{-6}$ 时，$z = \frac{|v_{\text{peak}} - \mu|}{\sigma}$；当基线恒定（$\sigma \le 10^{-6}$，如正常期 5xx 错误率恒为 `0`）时，若 $|v_{\text{peak}} - \mu| > 10^{-6}$，按显著突变赋予封顶分数 `z_score = 10.0`，否则为 `0.0`。
   - 仅保留 `z_score >= 2.5` 或 `|delta_pct| >= 20%` 的 Top-8 异常序列，平稳序列折叠为单行统计计数。
2. **Loki 无状态 `Drain3` 日志模板聚类 (`loki-mcp`)**：
   - **前置脱敏与掩码**：先执行敏感信息脱敏（掩码 `PASSWORD`、`TOKEN`、`KEY`、`Bearer`、`postgres://user:pass@`），并将 ISO 时间戳、IPv4、UUID、Hex TraceID 预归一化。
   - **无状态实例化**：每次工具调用内部创建全新的内存 `TemplateMiner`（配置 `depth=4, sim_th=0.5, max_children=100`），严禁跨请求共享内存树，确保多场景连续评测与离线回放 100% 确定性无串味。
   - **输出裁剪**：优先聚合 `FATAL/CRITICAL/ERROR/WARNING`，按 `count` 降序保留 Top-10 模板，Python Traceback 折叠标准库中间帧并硬截断单条样本至 `<= 500` 字符。
3. **Tempo 调用链瀑布摘要 (`tempo-mcp`)**：
   - 筛选故障窗内 `status=error` 或耗时超过 `min_duration_ms` 的代表性 Trace（最多 5 条），计算各 Span 自身独占耗时（Self-Time）占总耗时的百分比，仅输出关键路径 Span 树与异常属性（如 `db.statement`、`http.status_code`、异常事件）。
4. **Windows 与全容器兼容的受控变更执行 (`docker-ops-mcp-rw`)**：
   - 靶场目标业务容器统一使用 Docker **Named Volume**（`app_logs:/var/log/app`），不使用宿主机相对路径 Bind Mount，彻底规避 Windows Docker Desktop 下通过 `docker.sock` 执行容器重建时的宿主机路径解析不一致问题。
   - `rollback_service` 通过 **Docker Engine SDK** 读取目标容器既有网络挂载、Compose 标签与卷配置，仅将白名单受控镜像标签或环境变量切回服务注册表预置的 `stable_spec`，在原 Compose 网络内原子替换容器并保持服务别名连通。

---

## 4. 架构决策记录 (ADR)

| 编号 | 决策主题 | 最终选型 | 放弃方案 | 核心工程依据 |
| :--- | :--- | :--- | :--- | :--- |
| **ADR-01** | **控制面部署形态** | 模块化单体 (`FastAPI + LangGraph`) + 5 个独立 MCP 服务 | 拆分多个 Agent 业务微服务 | 消除内部编排 RPC 开销与分布式事务复杂度，仅沿工具权限边界做进程隔离 |
| **ADR-02** | **状态机与持久化** | `LangGraph` + `AsyncPostgresSaver` + 业务表双写同步 | 纯 ReAct 循环 / 内存 `MemorySaver` | 支持 `Send` 并行隔离取证、`interrupt/resume` 跨进程重启审批恢复及结构化 SQL 实时查询 |
| **ADR-03** | **可观测三大支柱** | `Prometheus` + `Loki` + `Grafana Tempo (单机)` + `OpenTelemetry` | 仅用指标+日志 / 重量级 ELK+Jaeger | 完整覆盖 Metrics/Logs/Traces 精准定位慢调用与级联超时；Tempo 单机仅占 ~128MB 内存 |
| **ADR-04** | **MCP 协议与读写隔离** | 5 个独立 `streamable-http` FastMCP 服务（RO `:8101~8104` / RW `:8105`） | 本地 Function Calling 混绑 | 诊断 Worker 物理上不挂载写工具；RW 服务独立 Token + HMAC 一次性票据校验；底座可平滑替换为 K8s MCP |
| **ADR-05** | **日志预过滤引擎** | MCP 服务端每次请求独立初始化无状态 `Drain3` | 原始日志直塞 LLM / 跨请求共享聚类树 | 千行重复报错秒级压缩为单条模板，且消除连续评测场景间的状态污染 |
| **ADR-06** | **故障域物理隔离** | 独立 `agent-db` (`PostgreSQL :5433`) 承载全部控制面与安全状态 | 复用靶场 `app-postgres` 或 `app-redis` | 确保靶场数据库或缓存宕机、打满时，Agent 接警、幂等、审批与防重放 100% 不受波及 |
| **ADR-07** | **安全自愈纵深防御** | 白名单分流 + 原子 CAS 异步审批 + Pre-Check + 10m 冷却锁 + 可补偿回滚 | 免审批自动执行 / 无条件承诺全动作回滚 | 覆盖并发连点、滞后审批现场已恢复、重启风暴及不可逆操作升级等真实生产边界 |
| **ADR-08** | **靶场解耦与双模评测** | Docker Compose `--profile` 解耦 + Docker SDK 无路径依赖操作 + Live/Snapshot 双模 | 强依赖 Kubernetes / 自由拼写查询语句 | 适配 16GB 开发机（总内存 ≤ 3.5GB）；高层语义工具使离线快照按规范化参数 100% 确定性命中 |
