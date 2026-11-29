# 域核心契约（Domain Contract）— 全体 Spec/开发的绑定接口

> 本契约由架构方定稿，**所有 Spec 与开发 Agent 必须遵守**；修改需记录 QUESTIONS.md。
> 实现位置：`platform/tidal/`（纯域核心，无 I/O，frozen 模型，100% 可单测）。

## 1. 任务状态机（tidal/statemachine.py）

```python
class TaskState(str, Enum):
    DRAFT = "DRAFT"; QUEUED = "QUEUED"; ADMITTED = "ADMITTED"; RUNNING = "RUNNING"
    CHECKPOINTED = "CHECKPOINTED"; PREEMPTED = "PREEMPTED"
    SUCCEEDED = "SUCCEEDED"; FAILED = "FAILED"; CANCELLED = "CANCELLED"; EXPIRED = "EXPIRED"

TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    DRAFT: {QUEUED, CANCELLED},
    QUEUED: {ADMITTED, CANCELLED, EXPIRED},
    ADMITTED: {RUNNING, QUEUED, FAILED, CANCELLED},   # QUEUED=准入后撤回
    RUNNING: {CHECKPOINTED, SUCCEEDED, FAILED, CANCELLED, PREEMPTED},
    CHECKPOINTED: {PREEMPTED, RUNNING, FAILED, CANCELLED},  # RUNNING=恢复执行
    PREEMPTED: {QUEUED, FAILED, CANCELLED},       # 重新排队；CANCELLED=D-012
    SUCCEEDED: set(), FAILED: {QUEUED},           # FAILED→QUEUED=手动重试
    CANCELLED: set(), EXPIRED: {QUEUED},          # EXPIRED→QUEUED=延期重排
}
TERMINAL = {SUCCEEDED, FAILED, CANCELLED, EXPIRED}
```
非法迁移抛 `InvalidTransition`。每次迁移产生 `TaskEvent`。
**D-012**：用户取消须对一切非终态有效（含 ADMITTED/CHECKPOINTED/PREEMPTED）；
apiserver 取消成功后发布 `task.cancel_requested` 事件（EventSink + outbox），由 scheduler/runner 编排 K8s Job 撤销。

## 2. 核心模型（tidal/models.py，Pydantic frozen）

```python
class TaskType(str, Enum): CODE_DEV="code_dev"; CODE_EVAL="code_eval"; REVIEW="review"; DOC="doc"; DATA="data"

class Task(BaseModel):  # model_config = ConfigDict(frozen=True)
    id: str                      # uuid4 hex
    tenant_id: str
    owner_uid: str
    task_type: TaskType
    title: str                   # 1..200 字符
    params: dict[str, Any]       # 按 task_type 的 schema 校验（边界层）
    priority: int = 50           # 0..100
    deadline: datetime | None = None
    idempotency_key: str | None = None
    state: TaskState = TaskState.DRAFT
    attempts: int = 0
    max_attempts: int = 3
    checkpoint_uri: str | None = None
    checkpoint_step: int = 0
    result_uri: str | None = None
    error: str | None = None
    est_cpu: float = 2.0         # vCPU
    est_mem_gb: float = 4.0
    est_duration_s: int = 1800
    tokens_used: int = 0
    cpu_seconds: float = 0.0
    created_at: datetime; updated_at: datetime
    queued_at: datetime | None; started_at: datetime | None; finished_at: datetime | None
    # 纯方法：
    def transition(self, to: TaskState, now: datetime, reason: str = "") -> tuple["Task", "TaskEvent"]: ...
    def with_checkpoint(self, uri: str, step: int, now: datetime) -> "Task": ...
    def with_usage(self, tokens: int, cpu_seconds: float, now: datetime) -> "Task": ...
    @property
    def is_terminal(self) -> bool: ...

class TenantQuota(BaseModel):  # frozen
    max_concurrent: int = 20
    daily_cpu_hours: float = 200.0
    daily_tokens: int = 20_000_000
    weight: float = 1.0          # DRF 权重

class Tenant(BaseModel):  # frozen
    id: str; owner_uid: str; display_name: str
    kind: Literal["employee", "team"] = "employee"
    namespace: str               # tidal-u-<uid> 或 tidal-t-<team>
    quota: TenantQuota
    created_at: datetime

class TaskEvent(BaseModel):  # frozen
    task_id: str; from_state: TaskState; to_state: TaskState
    ts: datetime; reason: str; actor: str   # actor: uid 或 "system:scheduler" 等

class HeadroomSnapshot(BaseModel):  # frozen
    ts: datetime
    margins: dict[str, float]    # 各信号裕量 0..1：ttft/tpot/queue_depth/kv_cache/cpu/mem/psi
    headroom: float              # = min(margins.values())，禁止加权平均
    window_open: bool
    admittable: bool             # window_open AND headroom >= theta_start（滞回后）
    pool_thresholds: dict[str, float]  # {"default":0.25,"tp8":0.35}

class UsageRecord(BaseModel):  # frozen
    tenant_id: str; task_id: str; ts: datetime
    tokens: int; cpu_seconds: float
```

## 3. 潮汐日历（tidal/calendar.py）

```python
class Override(str, Enum): AUTO="auto"; FORCE_OPEN="force_open"; FORCE_CLOSED="force_closed"

class TidalCalendar:  # 不可变配置对象
    def __init__(self, tz: str, weekday_windows: list[tuple[time, time]],  # 默认 [(18:00, 08:00)] 跨午夜（D-014）
                 weekend_all_day: bool, holidays: frozenset[date],
                 workday_overrides: frozenset[date],  # 调休上班日
                 override: Override, drain_lead: timedelta): ...
    def is_open(self, dt: datetime) -> bool: ...
    def next_transition(self, dt: datetime) -> datetime: ...
    def drain_start(self, dt: datetime) -> datetime | None: ...  # 关闭前 drain_lead
```
规则：节假日/周末全天开；调休上班日按工作日；跨午夜窗口 (18:00,08:00) 正确拆分（D-014）。

## 4. 公平调度（tidal/fairshare.py）

```python
def drf_allocate(candidates: Mapping[str, list[QueueEntry]],   # tenant_id -> 队首候选
                 usage: Mapping[str, ResourceUsage],          # 已用 cpu/mem 归一化
                 weights: Mapping[str, float],
                 capacity_slots: int) -> list[str]:           # 返回 task_ids（租户间加权 DRF+老化）
def edf_sort(entries: list[QueueEntry]) -> list[QueueEntry]:  # 租户内：deadline 升序(None最后)，同级 priority 降序，再 enqueue_seq
def aging_boost(entry: QueueEntry, now: datetime) -> float:   # 等待越久有效优先级越高，防饥饿
```
`QueueEntry`: task_id, tenant_id, priority, deadline, enqueue_seq, queued_at, est_cpu, est_mem_gb。

## 5. Headroom（tidal/headroom.py）

```python
def normalize_margin(value: float, redline: float, direction: Literal["lower_better","higher_better"]) -> float
def compute_headroom(signals: Mapping[str, float], redlines: Mapping[str, float]) -> HeadroomSnapshot  # min 合成
class Hysteresis:  # θ_start=0.25, θ_stop=0.15, stop 需连续 2 周期（D-019）
    def update(self, headroom: float, window_open: bool) -> bool:  # 返回 admittable
```

## 6. Repository 协议（tidal/ports.py，typing.Protocol）

```python
class TaskRepo(Protocol):
    async def get(self, task_id: str) -> Task | None
    async def save(self, task: Task) -> None                     # upsert，乐观锁 updated_at
    async def by_idempotency(self, tenant_id: str, key: str) -> Task | None
    async def list(self, tenant_id: str | None, state: TaskState | None, page: int, limit: int) -> tuple[list[Task], int]
    async def count_running(self, tenant_id: str) -> int

class QueueRepo(Protocol):
    async def enqueue(self, entry: QueueEntry) -> None
    async def dequeue_batch(self, limit: int, exclude_tenants: frozenset[str]) -> list[QueueEntry]  # PG: FOR UPDATE SKIP LOCKED
    async def position(self, task_id: str) -> int                # 排队位置（租户内+全局）
    async def requeue(self, entry: QueueEntry) -> None
    async def depth(self) -> dict[str, int]                      # 全局/每租户

class TenantRepo(Protocol): get / save / list / by_owner
class AuditRepo(Protocol):
    async def append(self, entry: AuditEntry) -> str             # 返回哈希链 hash（prev_hash+content）
    async def query(self, tenant_id: str | None, page: int, limit: int) -> tuple[list[AuditEntry], int]
class UsageRepo(Protocol): record / daily_totals(tenant_id, day) -> UsageRecord 聚合
class EventSink(Protocol): async def publish(self, event: TaskEvent) -> None
class CheckpointStore(Protocol): async def put(task_id, step, blob: bytes) -> str(uri); async def get(uri) -> bytes
class JobLauncher(Protocol):  # runner 实现，scheduler 依赖此抽象而非直接 K8s
    async def launch(self, task: Task, tenant: Tenant) -> str    # 返回 job name
    async def cancel(self, job_name: str) -> None
    async def signal_drain(self, job_name: str) -> None
class MetricsSource(Protocol):  # watchdog 依赖，Prometheus 适配器实现
    async def query_signals(self) -> dict[str, float]
```

## 7. 错误体系（tidal/errors.py）

`TidalError(Exception)` 基类含 `code: str, message: str`；子类：
`ValidationError(400)` `AuthError(401)` `ForbiddenError(403)` `NotFound(404)`
`Conflict(409)` `QuotaExceeded(429)` `InvalidTransition(409)` `WindowClosed(409)`
`UpstreamError(502)` `PreemptedError(内部)`。API 层统一映射信封。

## 8. 配置（tidal/config.py，pydantic-settings，环境变量前缀 TIDAL_）

关键默认值：`schedule_interval_s=5` `batch_max=500` `watchdog_interval_s=30`
`theta_start=0.25` `theta_stop=0.15` `tp8_theta_start=0.35` `stop_streak=2`（D-019 放宽）
`drain_lead_min=15` `density_cap_per_node=96` `tz=Asia/Shanghai`（D-018）
`weekday_window=18:00-08:00` `watermark_trigger=on` `watermark_low=0.30` `watermark_streak=4`（D-014）
`job_ttl_s=3600` `max_attempts=3` `node_cpu=256` `node_mem_gb=2048` `node_ssd_gb=16384`（Q-002）
`oauth2_issuer` `oauth2_client_id` `oauth2_introspection_url` `oauth2_userinfo_url`（D-015）
`harbor_registry` `object_store_tenant_prefix` `file_store_endpoint`（Q-009）
`kms_endpoint` `vault_master_key_ref`（D-017，开发态 LocalKMS）
`pg_dsn` `redis_url` `s3_endpoint` `model_gateway_url` `mcp_gateway_url`
`oauth2_jwks_url`（可选）`dev_auth_secret`（开发态 HMAC）。

## 9. API 与服务约定

- 响应信封：`{"success": bool, "data": Any|null, "error": {"code","message"}|null, "meta": {"total","page","limit"}|null}`
- 端口：apiserver 8000 / scheduler 8001 / runner 8002 / watchdog 8003 / modelgateway 8004 / mcpgateway 8005
- 每服务：`GET /healthz`（进程存活）`GET /readyz`（依赖就绪）`GET /metrics`（Prometheus）
- 认证：`Authorization: Bearer <JWT>`；claims：`sub`(uid) `tidal:tenant` `tidal:role`(employee/tenant-admin/platform-admin/auditor) `exp`。开发态 HMAC 签发，生产 OAuth2（自研 IdP，授权码流 + introspection/userinfo，D-015）。
- 任务提交：`POST /api/v1/tasks`（body: TaskCreate schema；header `Idempotency-Key` 可选）→ 201 信封
- 任务查询：`GET /api/v1/tasks?state=&page=&limit=`；`GET /api/v1/tasks/{id}`；`POST /api/v1/tasks/{id}/cancel`
- 队列视图：`GET /api/v1/queue/position/{task_id}`；潮汐状态：`GET /api/v1/tidal/status`（窗口/headroom/深度）
- 租户管理：`/api/v1/tenants`（platform-admin）；审计：`/api/v1/audit`；用量：`/api/v1/usage/daily`

## 10. K8s 资源约定（runner 渲染）

- namespace：`tidal-u-<uid>`；labels：`tidal.io/tenant` `tidal.io/task-id` `tidal.io/task-type` `tidal.io/managed-by=tidal`
- PriorityClass：`training=1000000` `inference=500000` `tidal-agent=100`（preemptionPolicy=PreemptLowerPriority，**D-013 训练最高**）
- Job 名：`tidal-<task_id[:8]>`；`ttlSecondsAfterFinished=3600`；`activeDeadlineSeconds=est_duration_s*2`；`backoffLimit=0`（重试由平台控制）
- Pod：runtimeClassName=gvisor（不可信类型）；requests=limits=est_cpu/est_mem_gb（Guaranteed QoS 便于配额核算，BE 混部由 Koordinator 管理）；
  nodeSelector `tidal.io/agent-allowed=true` + tolerations GPU 节点；密度上限由 scheduler 准入计数控制（96/节点，D-018）
- 每租户：ResourceQuota（cpu/mem/pods≤max_concurrent*2/pvc）、LimitRange 默认 2C4G、NetworkPolicy 默认拒绝+白名单（gateway/对象存储/DNS）、SA `tidal-agent` 最小权限
- Kueue：LocalQueue per namespace → ClusterQueue `tidal-cq`（cohort 借调 lendingLimit）；窗口开关 = `stopPolicy: HoldAndDrain`/`None`

## 11. Agent 运行时协议（agent-runtime/）

- Handler 插件接口：`class Handler(Protocol): async def run(self, ctx: TaskContext) -> HandlerResult`
- `TaskContext`：`task`（只读视图）`llm`（OpenAI 兼容客户端→model-gateway，自动带任务令牌）
  `mcp`（→mcp-gateway 代理）`artifacts.put(name, bytes)->uri` `checkpoint(step: int, blob: dict)->uri`
  `logger` `should_drain()->bool`（SIGTERM/文件信号）
- 检查点：步骤级；runner 发 drain 信号后 Handler 应在当前步骤边界保存并退出（exit code 75=可恢复抢占）
- 退出码约定：0=成功；1=不可重试失败；2=可重试失败；75=抢占/排水（已检查点）；76=超时自杀
- 产物与检查点 → S3 兼容对象存储 `tidal-artifacts/<tenant>/<task>/...`
- 心跳：每 30s 向 runner 上报（HTTP POST /internal/v1/heartbeat，含 step/tokens/cpu）

## 12. 网关协议

- model-gateway：`POST /v1/chat/completions` `GET /v1/models`（OpenAI 兼容）；
  上游端点配置 `endpoints: [{name: deepseek-v4.1-flash-1017, base_url, api_key_env, models:[...], weight}]`；
  租户令牌桶限流（Redis）；usage 逐请求计量→UsageRepo；流式 SSE 透传。
- mcp-gateway：`POST /mcp/{server_name}`（JSON-RPC 2.0 代理，streamable HTTP）；
  注册表 `mcp_servers(name, base_url, auth_ref, tool_allowlist, tool_hashes)`；
  **tool_uid 哈希钉住**（首次发现记录 hash，变更需管理员批准，防 rug pull）；
  凭据服务端注入，沙箱内只有平台任务令牌；全量调用审计。
- 平台 MCP Server（apiserver 内）：工具 `tidal_submit_task` `tidal_list_tasks` `tidal_get_task` `tidal_cancel_task` `tidal_queue_status`，供员工 IDE Agent 调用。

## 13. 结果分发与凭据模型（N-001/D-016/D-017，additive）

### 13.1 模型（frozen）
```python
class CredentialPurpose(str, Enum):
    GIT_PUSH="git_push"; GIT_CLONE="git_clone"; MCP="mcp"; FILE_SYNC="file_sync"; WEBHOOK="webhook"

class Credential(BaseModel):           # 密文存储，明文永不出 vault 进程
    id: str; owner_uid: str; purpose: CredentialPurpose
    host: str                          # git host/mcp server/webhook 域名（注册时白名单校验）
    scope: dict[str, Any]              # repo/branch/API 最小权限
    ciphertext: bytes; dek_wrapped: bytes   # 信封加密：KMS 主密钥 + 每凭据 DEK
    status: Literal["active","revoked","expired"]; expires_at: datetime | None
    created_at: datetime; last_used_at: datetime | None

class DistributionTarget(BaseModel):   # 随任务提交，不可变
    kind: Literal["git_push","file_sync","webhook","console"]
    host: str | None; repo: str | None; branch: str | None
    create_mr: bool = True; mr_title: str | None
    path_prefix: str | None            # file_sync 用户空间前缀
    webhook_url: str | None            # 白名单
    # 提交校验：host 须在 owner 已注册凭据 host 集合内（否则 400）

class DistributionRecord(BaseModel):
    id: str; task_id: str; owner_uid: str; target: DistributionTarget
    state: Literal["pending","distributing","delivered","failed","conflict_mr"]
    attempts: int = 0; result_ref: str | None    # commit SHA / MR URL / file URI
    error: str | None; created_at: datetime; updated_at: datetime
    # pending→distributing→{delivered|failed|conflict_mr}；failed→distributing（重试≤3）

class NotificationPreference(BaseModel):
    uid: str; channels: list[Literal["im","email","inapp"]]
    events: list[str]; im_webhook: str | None; email: str | None

class SettlementRecord(BaseModel):     # D-016 真实结算
    id: str; tenant_id: str; period: str        # "2026-11"
    cpu_hours: float; tokens: int; task_count: int
    amount: Decimal; currency: str = "CNY"
    state: Literal["pending","confirmed","settled","disputed"]
    confirmed_by: str | None; settled_at: datetime | None; created_at; updated_at
    # pending→confirmed→settled；pending/confirmed→disputed→confirmed（复核）
```
Task.params 扩展：`distribution: list[DistributionTarget]`、`context_refs: list[str]`
（用户上下文引用，经 mcp-gateway 以用户令牌 JIT 解析，任务结束清除）。

### 13.2 端口（additive to tidal/ports.py）
```python
class CredentialVault(Protocol):
    async def register(self, owner_uid, purpose, host, scope, plaintext: bytes, ttl_s) -> Credential
    async def revoke(self, cred_id, actor_uid) -> None        # 仅 owner 或 platform-admin
    async def list(self, owner_uid) -> list[Credential]       # 仅元数据，不含密文
    def use(self, cred_id, *, task_id, owner_uid) -> AsyncContextManager[bytes]
        # **fail-closed 强绑定**：校验 credential.owner_uid == owner_uid == task.owner_uid、
        # status==active、host 白名单、任务窗口内；JIT 解密→yield→清零；写审计；异常即吊销
    async def mint_jit_token(self, cred_id, *, task_id, scope, ttl_s) -> str
        # OAuth2 token exchange(RFC8693)/GitLab project token：最小 scope、TTL≤任务时长
class Distributor(Protocol):
    async def plan(self, task: Task) -> list[DistributionRecord]
    async def execute(self, record_id) -> DistributionRecord  # 服务端代理+vault.use+幂等
class Notifier(Protocol):
    async def notify(self, uid: str, event: str, payload: dict) -> None
class SettlementRepo(Protocol):
    async def generate(self, tenant_id, period) -> SettlementRecord
    async def transition(self, id, to_state, actor) -> SettlementRecord
```
实现：vault 库 = `tidal/adapters/vault.py`（KMS 接口 + LocalKMS 开发态 + 信封加密），
distributor/notifier 为控制面服务（**不在租户沙箱**）。

### 13.3 API（apiserver，信封同§9）
- `POST /api/v1/credentials`（注册：purpose/host/scope/secret/ttl）→201 元数据；`GET /api/v1/credentials`（本人元数据）；`DELETE /api/v1/credentials/{id}`（吊销）
- `GET /api/v1/tasks/{id}/distributions`；`POST /api/v1/distributions/{id}/retry`（owner）
- `GET/PUT /api/v1/notifications/preferences`（按 uid）
- `GET /api/v1/settlements?period=`；`POST /api/v1/settlements/generate`（platform-admin）；`POST /api/v1/settlements/{id}/{confirm|settle|dispute}`（tenant-admin/platform-admin，状态登记+审计）
- OAuth2：`GET /api/v1/auth/oauth2/login`→IdP 重定向；`GET /api/v1/auth/oauth2/callback`→code 换 token→introspection/userinfo→平台 JWT；`POST /api/v1/auth/oauth2/service-token`（client_credentials，内部）
- distributor 内部（服务令牌）：`POST /internal/v1/distribute/{task_id}`（任务终态触发）；git push 代理在 distributor 进程内执行（clone/apply patch/push 或建 MR），**凭据明文不出进程**。

### 13.4 安全不变量（测试必须覆盖）
1. 凭据查找键 = 不可变任务记录的 owner_uid，**绝不取自请求方运行时声明**。
2. vault.use 三重绑定校验任一不符 → 拒绝 + 告警 + 审计（跨用户错乱 fail-closed）。
3. 明文不落盘/不入日志/不进沙箱/不跨网络传输；JIT 令牌 TTL≤任务时长、结束即吊销。
4. git push 非快进 → 建 MR 回退（conflict_mr），**绝不 force-push**；push 前校验 repo/branch ∈ scope。
5. 每次凭据访问/分发/结算状态变更 → 哈希链审计；任务窗外使用 → 自动吊销。
6. 注册 host 白名单（统一仓 + 部门自建 host 注册表，Q-010）；webhook SSRF 防护。
