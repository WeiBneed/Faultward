# Faultward — API 与 MCP 工具契约设计

## 1. FastAPI 控制面 REST API 规范 (`:8080`)

### 1.1 鉴权与通用信封结构
- **控制面 API 鉴权**：请求头必须携带 `X-API-Key: <FAULTWARD_API_KEY>`。严格执行 **Fail-Closed**：服务端环境变量未配置密钥或请求密钥不匹配时，一律返回 `401 ERR_UNAUTHORIZED`。
- **Alertmanager Webhook 鉴权**：使用 Alertmanager 原生 `http_config.authorization` 配置标准请求头 `Authorization: Bearer <WEBHOOK_SECRET>`，严格遵循 Fail-Closed。
- **统一 JSON 响应信封**：
  ```json
  {
    "code": "OK",
    "message": "success",
    "data": {},
    "request_id": "req_01jfk92a8c"
  }
  ```

### 1.2 标准业务错误码
| HTTP 状态码 | 业务错误码 (`code`) | 触发条件 |
| :---: | :--- | :--- |
| `400` | `ERR_VALIDATION` | 请求体 JSON 或查询参数不符合 Pydantic Schema |
| `401` | `ERR_UNAUTHORIZED` | 缺失或无效的 `X-API-Key` / Webhook `Bearer` Token |
| `404` | `ERR_NOT_FOUND` | 指定的 `incident_id` 不存在 |
| `409` | `ERR_INVALID_STATE` | 工单当前不在 `awaiting_approval` 状态，或已超过 15 分钟审批有效期 |
| `409` | `ERR_TICKET_REPLAY` | 一次性 `approval_ticket` 已消费、已过期、签名无效或参数哈希不匹配 |
| `429` | `ERR_COOLDOWN_ACTIVE` | 目标服务正处于 10 分钟写操作冷却保护期内 |
| `500` | `ERR_INTERNAL` | 服务端内部未预期异常（响应体仅返回脱敏提示，完整堆栈记入日志与审计表） |

---

### 1.3 REST 端点详细契约

#### (1) `POST /webhooks/alertmanager` — 接收告警与恢复事件
- **鉴权**：`Authorization: Bearer <WEBHOOK_SECRET>`
- **请求体（Alertmanager v4 标准格式）**：
  ```json
  {
    "version": "4",
    "status": "firing",
    "alerts": [
      {
        "status": "firing",
        "labels": {
          "alertname": "OrderHighErrorRate5xx",
          "service": "order-service",
          "severity": "critical"
        },
        "annotations": {
          "summary": "order-service 5xx error rate > 20%"
        },
        "startsAt": "2026-12-23T06:00:00Z",
        "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": "7b91e2c4a801f3d2"
      }
    ]
  }
  ```
- **响应（HTTP `202 Accepted` 或 `200 OK`）**：
  - 新建诊断工单（`202`）：`{"code": "OK", "data": {"incident_id": "inc_20261223_a1b2c3", "action": "created"}}`
  - 合并入 2 分钟活跃工单（`200`）：`{"code": "OK", "data": {"incident_id": "inc_20261223_a1b2c3", "action": "merged"}}`
  - 重复推送幂等跳过（`200`）：`{"code": "OK", "data": {"incident_id": "inc_20261223_a1b2c3", "action": "deduped"}}`
  - 已恢复通知更新状态或无活跃工单忽略（`200`）：`{"code": "OK", "data": {"incident_id": null, "action": "ignored_resolved"}}`

#### (2) `GET /api/v1/incidents` — 分页查询工单列表
- **鉴权**：`X-API-Key`
- **Query 参数**：`status`（可选，按状态过滤）、`since`（可选，ISO8601 UTC 时间戳，供评测脚本按批次过滤新工单）、`limit`（默认 `20`，最大 `100`）、`offset`（默认 `0`）
- **响应 `data`（HTTP `200 OK`）**：
  ```json
  {
    "total": 1,
    "items": [
      {
        "incident_id": "inc_20261223_a1b2c3",
        "status": "awaiting_approval",
        "severity": "critical",
        "affected_services": ["order-service", "api-gateway"],
        "top_hypothesis_summary": "order-service v2-buggy 发布引入除零异常导致级联 500",
        "top_confidence": 0.91,
        "action_type": "rollback_service",
        "created_at": "2026-12-23T06:00:05Z",
        "expires_at": "2026-12-23T06:15:40Z"
      }
    ]
  }
  ```

#### (3) `GET /api/v1/incidents/{incident_id}` — 获取工单完整诊断与审计详情
- **鉴权**：`X-API-Key`
- **响应 `data`（HTTP `200 OK`）**：返回完整工单对象，包含 `evidence[]`、`hypotheses[]`、`remediation_plan`、`active_firing_count`、`alerts_resolved_at`、`total_tokens`、`cost_usd` 以及按时间升序排列的 `audit_logs[]`。

#### (4) `POST /api/v1/incidents/{incident_id}/approve` — 批准自愈预案（同步原子抢锁 + 异步唤醒）
- **鉴权**：`X-API-Key`
- **请求体**：
  ```json
  {
    "approver": "oncall-sre",
    "comment": "确认 v2-buggy 回归异常，批准回滚至 v1-stable"
  }
  ```
- **服务端执行语义**：
  1. 在当前 HTTP 请求内**同步**校验工单处于 `awaiting_approval` 且未过 15m TTL、目标服务未处于 10m 冷却期；
  2. 执行数据库原子 CAS 将状态切换为 `executing` 并签发一次性 HMAC `approval_ticket`（`ticket_purpose="execute"`；若 `is_compensatable=True`，同事务追加签发绑定 `{"name": "<service>", "target_version": "previous"}` 的 `ticket_purpose="compensate"` 备用补偿票据）落库；
  3. 投递后台异步任务运行 `Command(resume={"approved": True, "ticket": ..., "compensate_ticket": ...})`（驱动 `PreCheck → ExecuteAction → VerifyHealth → Rollback`），立即返回 HTTP **`202 Accepted`**，避免 60 秒健康探针阻塞 HTTP 连接。
- **响应 `data`（HTTP `202 Accepted`）**：
  ```json
  {
    "incident_id": "inc_20261223_a1b2c3",
    "ticket_id": "tkt_8f3a91c2d4e5",
    "status": "executing"
  }
  ```

#### (5) `POST /api/v1/incidents/{incident_id}/reject` — 拒绝自愈预案并归档
- **鉴权**：`X-API-Key`
- **请求体**：`{"approver": "oncall-sre", "reason": "计划由研发热修发布，不执行容器回滚"}`
- **服务端执行语义**：执行原子 CAS（`awaiting_approval -> rejected`）后调度 `Command(resume={"approved": False, "approver": ..., "reason": ...})` 正常终结 LangGraph Checkpoint，避免线程残留。
- **响应 `data`（HTTP `200 OK`）**：`{"incident_id": "inc_20261223_a1b2c3", "status": "rejected"}`

#### (6) `GET /health` 与 `GET /metrics`
- `GET /health`：无需鉴权，返回 `{"status": "ok", "agent_db": "ok"}`（数据库不可达时返回 `503`）。
- `GET /metrics`：暴露 Prometheus 文本指标，包含 `faultward_incidents_total{status}`、`faultward_node_duration_seconds{node}`、`faultward_llm_tokens_total{model,type}`、`faultward_llm_cost_usd_total`、`faultward_invalid_tool_calls_total{server}`。

---

## 2. 5 个独立 MCP Server 工具契约（全 `streamable-http`）

### 2.1 传输协议与统一鉴权规范
- **端点路径**：每个 FastMCP 服务统一挂载 `/mcp`（`streamable-http` 标准协议端点）与 `/health`（存活探针）。
- **HTTP 层 Bearer 鉴权（ASGI Middleware · Fail-Closed）**：
  - 只读服务（`:8101` ~ `:8104`）：强制校验 `Authorization: Bearer <MCP_RO_TOKEN>`；
  - 受控写服务（`:8105`）：强制校验独立的 `Authorization: Bearer <MCP_RW_TOKEN>`，确保只读 Worker 即使尝试越权访问 `:8105` 也在网络鉴权层直接被 `401` 拦截。

---

### 2.2 `prometheus-mcp` (`:8101` · `READ_ONLY` · 预算 `≤ 1,000 tokens`)

#### `get_service_golden_signals(service: str, start: str, end: str)`
- **功能**：对比基线窗（自动按 `start` 向前推 15 分钟）与故障窗 `[start, end]` 的 QPS、5xx 错误率、P95/P99 延迟、进程 CPU 与内存使用率。
- **返回 JSON Schema**：
  ```json
  {
    "service": "order-service",
    "incident_window": ["2026-12-23T05:55:00Z", "2026-12-23T06:02:00Z"],
    "baseline_window": ["2026-12-23T05:40:00Z", "2026-12-23T05:55:00Z"],
    "signals": [
      {
        "metric": "error_rate_5xx_ratio",
        "baseline_avg": 0.0,
        "incident_avg": 0.84,
        "peak": 0.96,
        "delta_pct": null,
        "z_score": 10.0,
        "first_breach_ts": "2026-12-23T05:59:50Z",
        "is_anomalous": true
      }
    ],
    "normal_signals_collapsed": "3 signals within normal baseline (<20% delta, z_score < 2.5)"
  }
  ```

#### `detect_metric_anomalies(service: str, start: str, end: str)`
- **功能**：扫描该服务关联中间件导出指标（PostgreSQL 连接数/慢查询/锁等待、Redis 内存/命中率/存活探针），按 `z_score` 降序返回 Top-8 异常序列（字段结构同 `signals[]`）。

#### `list_firing_alerts()`
- **功能**：查询 Prometheus `/api/v1/alerts` 当前实时 `firing` 告警列表。
- **返回 JSON Schema**：`{"firing_count": 1, "alerts": [{"alertname": "OrderHighErrorRate5xx", "service": "order-service", "state": "firing", "active_at": "2026-12-23T06:00:00Z"}]}`

---

### 2.3 `loki-mcp` (`:8102` · `READ_ONLY` · 无状态 `Drain3` · 预算 `≤ 1,800 tokens`)

#### `get_error_log_clusters(service: str, start: str, end: str, top_n: int = 10)`
- **功能**：查询目标服务在 `[start, end]` 内的错误/警告日志（无错误时回退采样最近 20 条 `INFO`），执行脱敏与全新无状态 `Drain3` 聚类。
- **返回 JSON Schema**：
  ```json
  {
    "service": "order-service",
    "total_matched_lines": 1420,
    "clusters": [
      {
        "cluster_id": 1,
        "level": "ERROR",
        "count": 1412,
        "template": "ZeroDivisionError: division by zero in calculate_discount (order_id=<*>, version=v2-buggy)",
        "first_seen": "2026-12-23T05:59:48Z",
        "last_seen": "2026-12-23T06:01:55Z",
        "sample_trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
        "sample_line": "2026-12-23T05:59:48Z ERROR [order-service] ZeroDivisionError: division by zero..."
      }
    ]
  }
  ```

#### `search_logs_by_trace(trace_id: str, start: str, end: str)`
- **功能**：按 `trace_id` 跨所有业务服务检索单次调用链完整脱敏日志（最多 30 行，单行 `<= 500` 字符）。
- **返回 JSON Schema**：`{"trace_id": "4bf9...", "entries": [{"ts": "...", "service": "api-gateway", "level": "ERROR", "msg": "..."}]}`

---

### 2.4 `tempo-mcp` (`:8103` · `READ_ONLY` · 预算 `≤ 1,000 tokens`)

#### `find_slow_or_error_traces(service: str, start: str, end: str, min_duration_ms: int = 500, limit: int = 5)`
- **功能**：检索故障窗内涉及目标服务的报错或慢请求 Trace 摘要列表（`limit <= 5`）。
- **返回 JSON Schema**：
  ```json
  {
    "service": "api-gateway",
    "traces": [
      {
        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
        "root_service": "api-gateway",
        "root_operation": "POST /orders",
        "start_time": "2026-12-23T05:59:51Z",
        "duration_ms": 3042.5,
        "has_error": true,
        "bottleneck_service": "payment-service",
        "bottleneck_pct": 98.4
      }
    ]
  }
  ```

#### `get_trace_waterfall(trace_id: str)`
- **功能**：拉取指定 `trace_id` 的完整 Span 树，计算各跳独占耗时占比并提取关键错误标签。
- **返回 JSON Schema**：
  ```json
  {
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "total_duration_ms": 3042.5,
    "spans": [
      {
        "span_id": "a1b2c3d4e5f60001",
        "parent_span_id": null,
        "service": "api-gateway",
        "operation": "POST /orders",
        "duration_ms": 3042.5,
        "self_time_ms": 11.2,
        "self_time_pct": 0.37,
        "status": "ERROR",
        "attributes": {"http.status_code": 504}
      }
    ]
  }
  ```

---

### 2.5 `docker-ops-mcp-ro` (`:8104` · `READ_ONLY` · 预算 `≤ 700 tokens`)

- **`list_lab_containers()`**：列出受监控业务与靶场中间件容器状态摘要：`{"containers": [{"name": "order-service", "status": "running", "health": "healthy", "restart_count": 0, "image": "..."}]}`
- **`inspect_container(name: str)`**：返回目标容器状态详情（`status`、`exit_code`、`oom_killed`、`started_at`、`finished_at`、内存限额及**已掩码脱敏**的环境变量字典 `env`）。
- **`get_container_stats(name: str)`**：返回单次快照 `{"name": "order-service", "cpu_pct": 4.2, "mem_usage_mb": 248.5, "mem_limit_mb": 256.0, "mem_pct": 97.07}`。
- **`get_container_logs_tail(name: str, lines: int = 30)`**：读取 Docker 引擎尾部日志（`lines <= 50`，脱敏并单行截断 `500` 字符），用于容器启动崩溃尚未写入日志卷时的兜底取证。

---

### 2.6 `docker-ops-mcp-rw` (`:8105` · `WRITE_GUARDED` · 强校验票据与白名单)

- **允许操作的目标白名单（`ALLOWED_WRITE_TARGETS`）**：`["api-gateway", "order-service", "payment-service", "app-postgres", "app-redis"]`。任何针对 `agent-db`、`sre-agent`、`prometheus`、`loki`、`tempo`、`alertmanager` 及未知容器的调用直接拒绝。
- **暴露工具列表**：
  1. `restart_container(name: str, ticket: dict, dry_run: bool = False)`
  2. `start_container(name: str, ticket: dict, dry_run: bool = False)`
  3. `rollback_service(name: str, target_version: str, ticket: dict, dry_run: bool = False)`（支持 `target_version="v1-stable" | "previous"`：正向执行前自动按 `incident_id` 持久化 `before_state` 容器快照，补偿回滚传入 `"previous"` 精确还原；是否跳过冷却锁完全由服务端验签数据库内 `ticket_purpose == "compensate"` 决定）
  4. `flush_redis_prefix(prefix: str, ticket: dict, dry_run: bool = False)`（强制校验非空安全前缀白名单，禁止空字符串 `""` 或通配符 `"*"`，底层使用 `SCAN + DEL` 分批清理防阻塞）
- **统一返回 JSON Schema**：
  ```json
  {
    "executed": true,
    "dry_run": false,
    "action_type": "rollback_service",
    "target_service": "order-service",
    "before_state": {"status": "running", "app_version": "v2-buggy"},
    "after_state": {"status": "running", "app_version": "v1-stable"},
    "detail": "Replaced container order-service on compose network with stable spec (APP_VERSION=v1-stable)"
  }
  ```

---

## 3. `approval_ticket` 签名与校验规范

### 3.1 票据 JSON 结构
```json
{
  "ticket_id": "tkt_8f3a91c2d4e5",
  "incident_id": "inc_20261223_a1b2c3",
  "ticket_purpose": "execute",
  "action_type": "rollback_service",
  "target_service": "order-service",
  "params_hash": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "approver": "oncall-sre",
  "expires_at": "2026-12-23T06:10:00Z",
  "signature": "4e9a7b..."
}
```

### 3.2 确定性签名算法与规范 `params` 映射
1. **规范 `params` 字典**（严格排除 `ticket` 与 `dry_run`）：
   - `restart_container` / `start_container`：`{"name": "<service>"}`
   - `rollback_service`：`{"name": "<service>", "target_version": "<version>"}`
   - `flush_redis_prefix`：`{"prefix": "<prefix>"}`
2. **`params_hash` 计算**：`sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()`。
3. **签名原文拼接**：`f"{ticket_id}|{incident_id}|{ticket_purpose}|{action_type}|{target_service}|{params_hash}|{approver}|{expires_at}"`。
4. **HMAC 计算与比对**：使用 `TICKET_HMAC_SECRET` 计算 `hmac.new(secret, message, hashlib.sha256).hexdigest()`，校验时必须使用 `hmac.compare_digest` 防止时序侧信道攻击。
