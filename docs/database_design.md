# Faultward — 数据库设计文档 (`agent-db`)

> **数据库实例**：独立容器 `agent-db`（`postgres:16-alpine`，宿主机端口映射 `5433 -> 5432`），与靶场业务库 `app-postgres` (`5432`) **物理故障域完全隔离**。  
> **连接驱动**：Python `psycopg[binary]` + `psycopg_pool.AsyncConnectionPool`。  
> **LangGraph 框架表**：`AsyncPostgresSaver` 启动时调用 `await checkpointer.setup()` 自动创建并维护 `checkpoints`、`checkpoint_blobs`、`checkpoint_writes`、`checkpoint_migrations` 表，业务层不直接修改框架表。

---

## 1. 实体关系图 (ER Diagram)

```mermaid
erDiagram
    incidents ||--o{ alert_dedup : "merges"
    incidents ||--o{ approval_tickets : "authorizes"
    incidents ||--o{ audit_logs : "records"

    incidents {
        varchar incident_id PK
        varchar status
        varchar severity
        timestamptz earliest_alert_starts_at
        int active_firing_count
        timestamptz alerts_resolved_at
        jsonb affected_services
        jsonb alert_fingerprints
        jsonb alert_payloads
        jsonb evidence
        jsonb hypotheses
        jsonb remediation_plan
        int total_tokens
        numeric cost_usd
        timestamptz expires_at
        timestamptz created_at
        timestamptz updated_at
    }

    alert_dedup {
        varchar dedup_key PK
        varchar fingerprint
        varchar incident_id FK
        varchar last_status
        timestamptz created_at
        timestamptz updated_at
    }

    approval_tickets {
        varchar ticket_id PK
        varchar incident_id FK
        varchar ticket_purpose
        varchar action_type
        varchar target_service
        varchar params_hash
        varchar approver
        timestamptz expires_at
        timestamptz consumed_at
        timestamptz created_at
    }

    service_cooldowns {
        varchar target_service PK
        varchar last_incident_id
        varchar last_action_type
        timestamptz last_action_at
        timestamptz cooldown_until
    }

    audit_logs {
        bigserial id PK
        varchar incident_id FK
        varchar node_name
        varchar event_type
        jsonb payload
        int latency_ms
        timestamptz created_at
    }
```

---

## 2. 核心业务表字段规范

### 2.1 `incidents`（故障工单主表）
| 字段名 | 类型 | 约束 | 字段含义 |
| :--- | :--- | :--- | :--- |
| `incident_id` | `VARCHAR(64)` | `PRIMARY KEY` | 工单唯一编号，同时作为 LangGraph `thread_id`（格式如 `inc_20261223_a1b2c3`） |
| `status` | `VARCHAR(32)` | `NOT NULL CHECK (...)` | 12 个标准状态枚举之一（见下方 DDL 约束） |
| `severity` | `VARCHAR(16)` | `NOT NULL CHECK (...)` | 当前工单合并告警中的最高严重等级：`critical` / `warning` / `info` |
| `earliest_alert_starts_at` | `TIMESTAMPTZ` | `NOT NULL` | 关联告警中最早的 `startsAt`（作为时间窗锚点 $t_0$） |
| `active_firing_count` | `INTEGER` | `NOT NULL DEFAULT 1` | 当前仍处于 `firing` 状态的关联告警数 |
| `alerts_resolved_at` | `TIMESTAMPTZ` | `NULL` | 所有关联告警均收到 `resolved` 通知的时间戳（辅助 `PreCheck` 判定） |
| `affected_services` | `JSONB` | `NOT NULL DEFAULT '[]'` | 受影响微服务名称数组，如 `["api-gateway", "order-service"]` |
| `alert_fingerprints` | `JSONB` | `NOT NULL DEFAULT '[]'` | 合并入本工单的所有 Alertmanager `fingerprint` 数组 |
| `alert_payloads` | `JSONB` | `NOT NULL DEFAULT '[]'` | 原始告警摘要列表（供 UI 与审计展示） |
| `evidence` | `JSONB` | `NOT NULL DEFAULT '[]'` | 经确定性预过滤与去重后的 `EvidenceItem` 数组 |
| `hypotheses` | `JSONB` | `NOT NULL DEFAULT '[]'` | 经引用 ID 校验后的 Top-3 `RootCauseHypothesis` 数组 |
| `remediation_plan` | `JSONB` | `NULL` | `RemediationPlanModel` 结构化对象（含自愈动作或 `manual_runbook`） |
| `total_tokens` | `INTEGER` | `NOT NULL DEFAULT 0` | 本工单全生命周期累计消耗的 LLM Token 总数 |
| `cost_usd` | `NUMERIC(10,6)` | `NOT NULL DEFAULT 0` | 按快慢模型单价折算的累计调用成本（美元） |
| `expires_at` | `TIMESTAMPTZ` | `NULL` | `awaiting_approval` 挂起态审批截止时间（进入挂起时设为 `NOW() + 15m`） |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 工单创建时间（UTC） |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 最近一次状态或数据更新时间（UTC） |

### 2.2 `alert_dedup`（单告警幂等与状态追踪表）
| 字段名 | 类型 | 约束 | 字段含义 |
| :--- | :--- | :--- | :--- |
| `dedup_key` | `VARCHAR(128)` | `PRIMARY KEY` | `sha256(fingerprint + ":" + starts_at_iso)`，防止同一告警实例重复触发 |
| `fingerprint` | `VARCHAR(64)` | `NOT NULL` | Alertmanager 原始告警指纹 |
| `incident_id` | `VARCHAR(64)` | `NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE` | 归属的故障工单 ID |
| `last_status` | `VARCHAR(16)` | `NOT NULL DEFAULT 'firing'` | 该告警实例最新状态：`firing` / `resolved` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 首次接入时间 |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 状态最后更新时间 |

### 2.3 `approval_tickets`（一次性审批防重放票据表）
| 字段名 | 类型 | 约束 | 字段含义 |
| :--- | :--- | :--- | :--- |
| `ticket_id` | `VARCHAR(64)` | `PRIMARY KEY` | 一次性票据唯一 ID（如 `tkt_8f3a91c2d4e5`） |
| `incident_id` | `VARCHAR(64)` | `NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE` | 绑定的故障工单 ID |
| `ticket_purpose` | `VARCHAR(16)` | `NOT NULL DEFAULT 'execute' CHECK (...)` | 票据用途：`execute`（正向执行） / `compensate`（验证失败后的专用补偿回滚，跳过冷却锁） |
| `action_type` | `VARCHAR(64)` | `NOT NULL` | 授权执行的白名单动作枚举 |
| `target_service` | `VARCHAR(64)` | `NOT NULL` | 授权操作的目标容器服务名 |
| `params_hash` | `VARCHAR(64)` | `NOT NULL` | 规范化 JSON 参数的 SHA-256 哈希，防止执行参数被篡改 |
| `approver` | `VARCHAR(64)` | `NOT NULL` | 批准人账号/标识 |
| `expires_at` | `TIMESTAMPTZ` | `NOT NULL` | 票据有效截止时间（签发后 `+10 分钟`） |
| `consumed_at` | `TIMESTAMPTZ` | `NULL` | 实际消费时间戳；`NULL` 代表未消费 |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 票据签发时间 |

### 2.4 `service_cooldowns`（服务级写操作冷却锁表）
| 字段名 | 类型 | 约束 | 字段含义 |
| :--- | :--- | :--- | :--- |
| `target_service` | `VARCHAR(64)` | `PRIMARY KEY` | 受保护的目标微服务名（如 `order-service`） |
| `last_incident_id` | `VARCHAR(64)` | `NOT NULL` | 最近一次执行写操作的工单 ID |
| `last_action_type` | `VARCHAR(64)` | `NOT NULL` | 最近一次执行的写动作类型 |
| `last_action_at` | `TIMESTAMPTZ` | `NOT NULL` | 最近一次写操作发生时间 |
| `cooldown_until` | `TIMESTAMPTZ` | `NOT NULL` | 冷却锁到期时间（`last_action_at + 10 分钟`） |

### 2.5 `audit_logs`（全链路操作审计表）
| 字段名 | 类型 | 约束 | 字段含义 |
| :--- | :--- | :--- | :--- |
| `id` | `BIGSERIAL` | `PRIMARY KEY` | 全局自增审计流水号 |
| `incident_id` | `VARCHAR(64)` | `NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE` | 关联的工单 ID |
| `node_name` | `VARCHAR(64)` | `NOT NULL` | 触发记录的节点或模块名（如 `LogsWorker`、`ExecuteAction`、`ApprovalAPI`） |
| `event_type` | `VARCHAR(32)` | `NOT NULL` | 事件分类：`webhook` / `tool_call` / `gate` / `verify` / `approval` / `pre_check` / `execute` / `health_probe` / `rollback` / `recovery` |
| `payload` | `JSONB` | `NOT NULL DEFAULT '{}'` | 脱敏后的结构化审计上下文（入参、摘要、状态变更） |
| `latency_ms` | `INTEGER` | `NOT NULL DEFAULT 0` | 步骤耗时（毫秒），支撑阶段耗时统计 |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 记录写入时间（UTC） |

---

## 3. 完整可执行 SQL DDL (`migrations/001_init_agent_db.sql`)

```sql
CREATE TABLE IF NOT EXISTS incidents (
    incident_id              VARCHAR(64) PRIMARY KEY,
    status                   VARCHAR(32) NOT NULL CHECK (
        status IN (
            'triaging',
            'investigating',
            'verifying',
            'awaiting_approval',
            'executing',
            'resolved',
            'resolved_externally',
            'manual_required',
            'rolled_back',
            'rejected',
            'insufficient_evidence',
            'escalated'
        )
    ),
    severity                 VARCHAR(16) NOT NULL CHECK (
        severity IN ('critical', 'warning', 'info')
    ),
    earliest_alert_starts_at TIMESTAMPTZ NOT NULL,
    active_firing_count      INTEGER NOT NULL DEFAULT 1 CHECK (active_firing_count >= 0),
    alerts_resolved_at       TIMESTAMPTZ NULL,
    affected_services        JSONB NOT NULL DEFAULT '[]'::jsonb,
    alert_fingerprints       JSONB NOT NULL DEFAULT '[]'::jsonb,
    alert_payloads           JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence                 JSONB NOT NULL DEFAULT '[]'::jsonb,
    hypotheses               JSONB NOT NULL DEFAULT '[]'::jsonb,
    remediation_plan         JSONB NULL,
    total_tokens             INTEGER NOT NULL DEFAULT 0,
    cost_usd                 NUMERIC(10, 6) NOT NULL DEFAULT 0,
    expires_at               TIMESTAMPTZ NULL,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_incidents_status_created
    ON incidents (status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_incidents_recovery_scan
    ON incidents (status, updated_at)
    WHERE status IN ('triaging', 'investigating', 'verifying', 'executing');

CREATE TABLE IF NOT EXISTS alert_dedup (
    dedup_key   VARCHAR(128) PRIMARY KEY,
    fingerprint VARCHAR(64) NOT NULL,
    incident_id VARCHAR(64) NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    last_status VARCHAR(16) NOT NULL DEFAULT 'firing' CHECK (last_status IN ('firing', 'resolved')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_alert_dedup_incident
    ON alert_dedup (incident_id);

CREATE TABLE IF NOT EXISTS approval_tickets (
    ticket_id      VARCHAR(64) PRIMARY KEY,
    incident_id    VARCHAR(64) NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    ticket_purpose VARCHAR(16) NOT NULL DEFAULT 'execute' CHECK (ticket_purpose IN ('execute', 'compensate')),
    action_type    VARCHAR(64) NOT NULL,
    target_service VARCHAR(64) NOT NULL,
    params_hash    VARCHAR(64) NOT NULL,
    approver       VARCHAR(64) NOT NULL,
    expires_at     TIMESTAMPTZ NOT NULL,
    consumed_at    TIMESTAMPTZ NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tickets_incident
    ON approval_tickets (incident_id);

CREATE TABLE IF NOT EXISTS service_cooldowns (
    target_service   VARCHAR(64) PRIMARY KEY,
    last_incident_id VARCHAR(64) NOT NULL,
    last_action_type VARCHAR(64) NOT NULL,
    last_action_at   TIMESTAMPTZ NOT NULL,
    cooldown_until   TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id          BIGSERIAL PRIMARY KEY,
    incident_id VARCHAR(64) NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    node_name   VARCHAR(64) NOT NULL,
    event_type  VARCHAR(32) NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    latency_ms  INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_incident_time
    ON audit_logs (incident_id, created_at ASC);
```

---

## 4. 关键事务与双状态同步协议

### 4.1 业务表 `incidents` 与 LangGraph `Checkpointer` 双状态同步协议
- **职责划分**：
  - LangGraph `AsyncPostgresSaver` 负责保存完整的图运行时游标、`Send` 分支上下文及 `interrupt()` 恢复点；
  - `incidents` 表作为对外查询视图与状态锁表，使 Streamlit 控制台与 REST API 可通过毫秒级 SQL 直接读取工单列表、证据卡片与预案，无需反序列化二进制 Checkpoint Blob。
- **同步时机**：每个主图节点（`Triage`、`DeterministicGate`、`CausalVerify`、`RemediationPlan`、`PreCheck`、`ExecuteAction`、`VerifyHealth`、`Rollback` 及各终态节点）在退出前，统一调用 `IncidentRepository.sync_from_state(state)` 更新 `incidents` 表的 `status`、`evidence`、`hypotheses`、`remediation_plan` 与 `updated_at`，并追加一条 `audit_logs` 记录。

### 4.2 告警风暴 2 分钟活跃窗口聚合规则
收到 `status="firing"` 且未命中 `alert_dedup` 的新告警时，在同一个数据库事务内执行活跃工单查找（加行锁防并发重复建单）：
```sql
SELECT incident_id
FROM incidents
WHERE status IN ('triaging', 'investigating')
  AND created_at >= NOW() - INTERVAL '2 minutes'
ORDER BY created_at ASC
LIMIT 1
FOR UPDATE;
```
- **命中活跃早期工单**：写入 `alert_dedup`，将该告警的 `service`、`fingerprint` 并入该工单并递增 `active_firing_count`，返回 `action = "merged"`（**禁止**合并入已处于 `verifying`、`awaiting_approval` 或 `executing` 的工单，避免吞没新故障信号）。
- **未命中**：创建新 `incidents` 行与 `alert_dedup` 行，提交事务后启动后台异步图任务，返回 `action = "created"`。
- **拓扑作用域说明**：v1 单演练靶场固定为 3 服务单调用链拓扑，故直接按 `2m` 活跃早期窗口聚合；若接入多业务线生产集群，应在此查询中增加 `service_group` / 调用链拓扑交集过滤条件。

#### `resolved` 恢复事件幂等扣减 SQL
防止 Alertmanager 重复推送 `resolved` 导致 `active_firing_count` 重复扣减为负数：
```sql
UPDATE alert_dedup
SET last_status = 'resolved', updated_at = NOW()
WHERE dedup_key = $1 AND last_status = 'firing'
RETURNING incident_id;

-- 仅当上一步受影响行数 = 1 时执行扣减
UPDATE incidents
SET active_firing_count = GREATEST(active_firing_count - 1, 0),
    alerts_resolved_at  = CASE WHEN active_firing_count - 1 <= 0 THEN NOW() ELSE alerts_resolved_at END,
    updated_at          = NOW()
WHERE incident_id = $2;
```

### 4.3 审批通过同步原子 CAS 抢锁事务 (`POST /api/v1/incidents/{id}/approve`)
在返回 HTTP `202 Accepted` 并拉起后台 `Command(resume=...)` 任务**之前**，必须在单一事务内完成状态抢锁与票据落库，彻底杜绝并发双击竞态：
```sql
-- 1. 检查冷却锁（若存在未过期记录则回滚并返回 429 ERR_COOLDOWN_ACTIVE）
SELECT cooldown_until
FROM service_cooldowns
WHERE target_service = $1 AND cooldown_until > NOW();

-- 2. 原子 CAS 切换工单状态（若受影响行数 = 0 则返回 409 ERR_INVALID_STATE）
UPDATE incidents
SET status = 'executing',
    updated_at = NOW()
WHERE incident_id = $2
  AND status = 'awaiting_approval'
  AND (expires_at IS NULL OR expires_at > NOW())
RETURNING incident_id;

-- 3. 写入一次性执行票据（若 is_compensatable=True，同事务追加写入 ticket_purpose='compensate' 备用补偿票据，绑定 before_state 还原参数）
INSERT INTO approval_tickets (
    ticket_id, incident_id, ticket_purpose, action_type, target_service, params_hash, approver, expires_at
) VALUES ($3, $2, 'execute', $4, $1, $5, $6, NOW() + INTERVAL '10 minutes');
```

> `/reject` 接口执行对称的原子 CAS（`SET status = 'rejected' WHERE incident_id = $1 AND status = 'awaiting_approval'`），成功后调度 `Command(resume={"approved": False})` 收敛 LangGraph Checkpoint。

### 4.4 `docker-ops-mcp-rw` 一次性票据消费与冷却上锁事务
写权限 MCP 服务在执行真实容器操作前（`dry_run=False`），直连 `agent-db` 在单一事务内执行防重放消费、冷却二次核验与上锁（**严禁**依赖调用方传入布尔参数跳过冷却检查，一律以数据库内验签后的 `ticket_purpose` 为准）：
```sql
-- 1. 原子消费一次性票据（受影响行数 = 0 则拒绝并返回 ERR_TICKET_REPLAY）
UPDATE approval_tickets
SET consumed_at = NOW()
WHERE ticket_id = $1
  AND incident_id = $2
  AND ticket_purpose = $3
  AND action_type = $4
  AND target_service = $5
  AND params_hash = $6
  AND consumed_at IS NULL
  AND expires_at > NOW()
RETURNING ticket_purpose;

-- 2. 若返回 ticket_purpose = 'execute'：执行单条条件原子 UPSERT 核验并刷新 10 分钟冷却锁（规避首次插入时 SELECT FOR UPDATE 无行锁竞态）；
--    若受影响行数 = 0 说明冷却锁有效，必须回滚整个事务（连带回滚票据消费）并返回 429 ERR_COOLDOWN_ACTIVE；
--    若返回 ticket_purpose = 'compensate'：允许跳过冷却锁检查直接执行补偿回滚。
INSERT INTO service_cooldowns (
    target_service, last_incident_id, last_action_type, last_action_at, cooldown_until
) VALUES ($5, $2, $4, NOW(), NOW() + INTERVAL '10 minutes')
ON CONFLICT (target_service) DO UPDATE
SET last_incident_id = EXCLUDED.last_incident_id,
    last_action_type = EXCLUDED.last_action_type,
    last_action_at   = EXCLUDED.last_action_at,
    cooldown_until   = EXCLUDED.cooldown_until
WHERE service_cooldowns.cooldown_until <= NOW()
RETURNING target_service;
```

### 4.5 审批挂起超期回收定时 SQL（每 60s 执行）
```sql
UPDATE incidents
SET status = 'escalated', updated_at = NOW()
WHERE status = 'awaiting_approval' AND expires_at < NOW()
RETURNING incident_id;
```

---

## 5. 数据生命周期策略

| 表名 | 默认保留周期 | 清理与归档策略 |
| :--- | :---: | :--- |
| `alert_dedup` | `7 天` | 每日定时清理 `created_at < NOW() - INTERVAL '7 days'` 的历史幂等键 |
| `incidents` / `audit_logs` | `30 天` | 保留 30 天在线可查；评测套件在 `eval/runner.py` 批次开始前支持按标签隔离或清理测试工单 |
| `approval_tickets` | `90 天` | 安全合规凭据长期留存，满 90 天后随历史工单归档 |
| `service_cooldowns` | 实时覆盖 | 按 `target_service` 主键 `UPSERT`，仅保存每个服务最新一条冷却状态 |
