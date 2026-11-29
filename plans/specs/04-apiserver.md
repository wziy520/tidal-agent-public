# 04 — API Server 开发 Spec（TidalAgent 控制面接入层）

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：可执行开发稿
> 上游依据：`00-architecture-brief.md` v1.0、`01a-domain-contract.md` v1.0（**绑定契约**）、
> `research/04-agent-isolation-multitenancy.md`（审计/配额/计量）、`usecases/*`（模板共性）。
> 负责团队：apiserver 模块组。文件边界：`platform/services/apiserver/**` 与
> `platform/tests/unit/apiserver/**`；不得修改调度器、runner、watchdog、网关源码。
> 交付故事：US-001（SSO 登录）、US-002（表单提交）、US-003（API 幂等提交）、
> US-018（配额与计费）、US-019（审计日志）。

---

## 0. 阅读指引与不可协商约束

本 Spec 描述控制面接入层的**可运行实现**，不是概念设计。所有数据结构、错误码、路由与数据表
必须与 `01a-domain-contract.md` 一致；冲突时以契约为准，并在 `plans/QUESTIONS.md` 记录偏离。

不可协商的六条约束：

1. **统一信封**：所有 `/api/v1/**` 业务响应必须是 `{success,data,error,meta}`；健康检查、
   Prometheus 指标与 CSV 导出是明确例外。
2. **错误映射**：域错误 `TidalError` 子类必须映射为契约 §7 规定的 HTTP 状态码，禁止路由内
   自行拼装错误 JSON。
3. **认证**：请求必须携带 `Authorization: Bearer <JWT>`（控制台 SPA 可额外使用 HttpOnly
   Cookie）；JWT claims 固定为 `sub`、`tidal:tenant`、`tidal:role`、`exp`、`iat`、`jti`、`iss`、`aud`。
4. **提交边界**：apiserver 只把任务写到 `QUEUED` 并入库队列，**绝不直接调用 Kubernetes、
   绝不自行调度**；所有执行动作由 scheduler/runner 通过事件消费完成。
5. **审计不可变**：审计表只允许追加；哈希链由 `prev_hash + sha256(canonical(content))`
   计算；数据库层禁止 `UPDATE/DELETE/TRUNCATE`。
6. **TDD**：每个任务卡先写失败测试（RED），再写最小实现（GREEN），最后重构；单元测试使用
   `pytest-asyncio + httpx.AsyncClient(ASGITransport) + 内存 Repository`，覆盖率门槛 80%。

---

## 1. 范围、故事映射与文件边界

### 1.1 故事到模块的映射

| 故事 | 能力 | 主要路由/服务 | 关键测试对象 |
|---|---|---|---|
| US-001 | SSO 登录、身份与租户识别 | `/auth/*`、`auth/oidc.py`、`auth/jwt.py`、tenant provisioning | OIDC 回调、JWT 校验、首次登录建租户 |
| US-002 | 控制台表单提交 | `POST /api/v1/tasks`、`schemas/tasks.py`、`services/task_service.py` | 按 `task_type` 的判别式校验、模板默认值合并 |
| US-003 | API/CLI 幂等提交 | 同提交路由 + `Idempotency-Key` 处理 | 同键同体重放、同键异体冲突、并发唯一性 |
| US-018 | 配额执行与用量报表 | `services/quota_service.py`、`/usage/daily` | 软配额不拒绝、硬配额 429、日聚合、CSV |
| US-019 | 审计日志 | `services/audit_service.py`、`/audit*` | 哈希链、篡改定位、只增不改、RBAC 隔离 |

### 1.2 非目标

- 不实现调度算法、队列出队、K8s Job 渲染与状态回写（scheduler/runner 职责）。
- 不实现模型网关的 token 计量逻辑（model-gateway 写入 `UsageRepo`，apiserver 只读聚合）。
- 不实现审计 Merkle 批与 WORM 锚定（P1；本 Spec 预留 `audit_chain_head` 与 verify 接口）。
- 不实现真实计费结算（chargeback）；只做 showback 报表与 CSV 导出（Q-014）。

### 1.3 文件树（新增文件均受 800 行上限约束）

```text
platform/services/apiserver/
├── __init__.py
├── main.py                 # uvicorn 入口，读取 Settings
├── app.py                  # create_app(settings, repos) 应用工厂
├── settings.py             # APISettings(pydantic-settings, 前缀 TIDAL_)
├── deps.py                 # RepoBundle、get_*_repo、get_current_user、require_roles
├── envelopes.py            # ok()/error_envelope()/paginated() 构造函数
├── middleware.py           # RequestID + Envelope + 访问日志
├── error_mapping.py        # TidalError/HTTPException/ValidationError → 信封
├── auth/
│   ├── __init__.py
│   ├── jwt.py              # HMAC 签发/校验（开发态）、claims 解析
│   ├── oidc.py             # 授权码 + PKCE、state/nonce、JWKS 校验
│   └── deps.py             # current_user、require_roles、tenant_scope
├── routers/
│   ├── __init__.py
│   ├── health.py           # /healthz /readyz /metrics
│   ├── auth.py             # /api/v1/auth/*
│   ├── tasks.py            # /api/v1/tasks*
│   ├── tenants.py          # /api/v1/tenants*
│   ├── templates.py        # /api/v1/templates*
│   ├── audit.py            # /api/v1/audit*
│   ├── usage.py            # /api/v1/usage/*
│   ├── tidal_status.py     # /api/v1/tidal/status、/queue/position
│   └── mcp.py              # /mcp JSON-RPC（平台 MCP Server）
├── schemas/
│   ├── __init__.py
│   ├── common.py           # Envelope、PageMeta、TaskType 引用
│   ├── auth.py             # DevTokenRequest、TokenResponse、MeResponse
│   ├── tasks.py            # TaskCreate 判别式联合、TaskRead、CancelResult
│   ├── tenants.py          # TenantCreate、TenantRead、TenantUpdate
│   ├── templates.py        # TemplateCreate、TemplateRead、TemplateVersion
│   ├── audit.py            # AuditQuery、AuditEntryRead、AuditVerifyResult
│   └── usage.py            # UsageDailyRow、UsageDailyQuery
├── services/
│   ├── __init__.py
│   ├── task_service.py     # 提交/查询/取消，状态机调用
│   ├── tenant_service.py   # provisioning、租户 CRUD
│   ├── template_service.py # 模板校验、默认值合并、seed
│   ├── quota_service.py    # 软/硬配额判定
│   ├── audit_service.py    # 哈希链追加、查询、校验
│   ├── usage_service.py    # 日聚合、CSV
│   └── canonical.py        # canonical_json / hash 工具
└── repository/
    ├── __init__.py
    ├── protocols.py        # 复用并扩展 tidal/ports.py 的 Protocol
    ├── pg.py               # SQLAlchemy 2.0 async 适配器
    └── memory.py           # 仅测试使用的内存实现（也可放 tests 侧）
```

约定：`tidal/` 域核心只被调用，不允许在 apiserver 内复制状态机或模型；所有业务对象一律使用
`tidal.models` 的 frozen 模型，更新通过返回新对象完成。

---

## 2. 运行时架构与请求生命周期

### 2.1 分层

```text
HTTP → middleware(RequestID/Envelope) → router → auth deps → schema 校验
     → service(业务编排，纯同步/异步无 I/O 细节) → repository(Protocol 适配器) → PG/Redis
     → 同一事务内写 audit_entries + outbox_events → commit
```

- **Router**：只做参数绑定、权限依赖、调用 service、返回数据对象；不写 SQL、不拼信封。
- **Service**：编排领域模型、配额判定、幂等、审计；依赖注入的 Repository 接口。
- **Repository**：SQLAlchemy async 实现；测试注入内存实现；事务边界由 service 通过
  `async with repos.transaction()` 控制（Protocol 暴露 `session_factory`）。
- **Domain**：`tidal.statemachine`、`tidal.models`、`tidal.errors`。

### 2.2 一次提交的时序（US-002/US-003）

1. `RequestIDMiddleware` 生成或透传 `X-Request-ID`，写入 `request.state.request_id`。
2. 认证依赖解析 Bearer/Cookie JWT，得到 `Principal(uid, tenant_id, role)`；失败返回 401。
3. 租户作用域依赖校验：employee 只能操作自身租户；platform-admin 可用 `X-Tenant-Id` 指定。
4. Pydantic 以判别式联合校验 `TaskCreate`；模板存在时合并默认值后再次校验。
5. `QuotaService.check_hard()`：租户状态、速率、队列深度、单任务资源上限；命中返回 429。
6. `TaskService.submit()`：开启事务，检查幂等键 → 构造 `Task(state=DRAFT)` →
   `transition(QUEUED)` → `TaskRepo.save` → `QueueRepo.enqueue` → `AuditService.append`
   （同一事务）→ 插入 `outbox_events(task.submitted)` → commit。
7. `QuotaService.check_soft()` 在提交前读当日用量；超软配额不拒绝，只降低有效优先级并在响应头
   `X-Tidal-Quota-State: soft_exceeded`，同时写审计事件。
8. 中间件把返回的 `Task` 序列化为 `TaskRead`，包进信封，状态码 201（重放为 200）。

### 2.3 应用工厂与可测试性

```python
def create_app(settings: APISettings, repos: RepoBundle | None = None) -> FastAPI:
    app = FastAPI(title="tidal-apiserver", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.repos = repos or build_pg_bundle(settings)
    install_middleware(app)
    install_exception_handlers(app)
    install_routers(app, prefix="/api/v1")
    return app
```

测试只调用 `create_app(test_settings, memory_bundle())`，不启动 uvicorn、不连 PG/Redis。

---

## 3. 应用骨架与依赖注入（repo 工厂）

### 3.1 RepoBundle

```python
@dataclass(frozen=True)
class RepoBundle:
    tasks: TaskRepo
    queue: QueueRepo
    tenants: TenantRepo
    audits: AuditRepo
    usage: UsageRepo
    templates: TemplateRepo      # apiserver 扩展 Protocol
    events: EventSink
    outbox: OutboxRepo
    cache: CachePort             # Redis 抽象：rate_limit/state/status 快照
    transaction: Callable[[], AsyncContextManager[None]]
```

`get_task_repo(request) -> TaskRepo`、`get_tenant_repo` 等依赖函数只从 `request.app.state.repos`
取对象，禁止在路由内 new 适配器。这样测试替换与生产适配完全解耦，且满足「Repository 模式」。

### 3.2 事务与不可变

- Service 不直接持有 `AsyncSession`；`repos.transaction()` 保证任务写入、队列写入、审计追加与
  outbox 在同一事务内原子提交。
- 读取到的 `Task` 为 frozen 模型；任何修改调用 `transition()` / `with_usage()` 返回新对象，再
  `save()`；禁止原地赋值。
- 乐观锁：`TaskRepo.save` 以 `updated_at` 为版本条件；冲突重读并重试一次，仍失败抛 `Conflict`。

### 3.3 配置（APISettings，前缀 `TIDAL_`）

| 配置 | 默认 | 说明 |
|---|---|---|
| `api_prefix` | `/api/v1` | 业务路由前缀 |
| `dev_auth` | `true`（仅开发） | 开启 `/auth/dev-token` |
| `dev_auth_secret` | 空 | HMAC 密钥，生产必须为空且关闭 dev |
| `jwt_ttl_s` | `28800` | 会话 JWT 有效期 |
| `oidc_issuer` / `oidc_client_id` / `oidc_client_secret` | 空 | 生产 OIDC 配置 |
| `oidc_redirect_uri` | `http://localhost:8000/api/v1/auth/callback` | 回调地址白名单 |
| `oidc_role_claim` | `groups` | IdP 角色来源 claim |
| `pg_dsn` / `redis_url` | 空 | 依赖地址，启动时校验 |
| `submit_rate_per_min` | `10` | 每租户提交速率硬限 |
| `max_queue_depth_per_tenant` | `1000` | 队列深度硬限 |
| `max_task_cpu` / `max_task_mem_gb` | `8` / `32` | 单任务资源硬限 |
| `soft_priority_penalty` | `10` | 软配额超限后的有效优先级扣减 |
| `cost_cpu_hour` / `cost_per_1k_tokens` | `0.0` / `0.0` | showback 单价，部署时配置 |
| `audit_page_max` | `200` | 审计分页上限 |
| `cors_origins` | `[]` | 控制台来源白名单 |

无硬编码：上述值全部来自环境变量或 `deploy/` values；代码中只允许引用 `settings`。

---

## 4. 统一信封与异常映射

### 4.1 信封结构

```python
class ErrorBody(BaseModel):
    code: str
    message: str
    details: list[dict] | None = None   # 仅校验错误，脱敏后返回

class Envelope(BaseModel):
    success: bool
    data: Any | None
    error: ErrorBody | None
    meta: PageMeta | None               # 仅分页：{total,page,limit}
```

成功：`{"success": true, "data": ..., "error": null, "meta": null}`。
分页：`data` 为列表，`meta={total,page,limit}`。
错误：`{"success": false, "data": null, "error": {"code","message"}, "meta": null}`。

### 4.2 中间件职责

`EnvelopeMiddleware` 是 HTTP 栈最外层，按以下顺序工作：

1. 生成 `request_id` 与开始时间，写入 `request.state`；响应头回写 `X-Request-ID`。
2. 放行非 API 路径（`/healthz`、`/readyz`、`/metrics`、`/docs`、`/openapi.json`）与 CSV
   （`Content-Type: text/csv`）响应，原样返回。
3. 调用下游；捕获未处理异常 → 走 `error_mapping.map_exception()`。
4. 对成功 JSON 响应缓冲并解析：若已是信封（`request.state.enveloped=True` 或响应含
   `success/data/error` 三键）则不二次包装；否则包装为成功信封。
5. 204 响应保持 204 且无 body；204 不产生信封。
6. 记录 Prometheus 指标：`tidal_api_requests_total{method,route,status,code}` 与耗时直方图。

注意：异常处理器返回的信封必须设置 `request.state.enveloped = True`，避免中间件重复包装；
这是测试中必须覆盖的回归点（防止 `data: {success: true, ...}` 的嵌套信封）。

### 4.3 异常映射表（契约 §7 → HTTP）

| 异常 | HTTP | 错误码 | 典型场景 |
|---|---:|---|---|
| `ValidationError` | 400 | `VALIDATION_ERROR` | 参数非法、模板参数校验失败 |
| `RequestValidationError`（FastAPI） | 400 | `VALIDATION_ERROR` | 请求体/查询参数不合法 |
| `AuthError`（无/坏令牌） | 401 | `AUTH_REQUIRED` / `TOKEN_INVALID` | 缺少 Bearer、签名过期 |
| `ForbiddenError` | 403 | `FORBIDDEN` | RBAC 拒绝、跨租户访问 |
| `NotFound` | 404 | `NOT_FOUND` | 任务/模板/租户不存在 |
| `Conflict` | 409 | `CONFLICT` | 乐观锁冲突、重复资源 |
| 幂等指纹不一致 | 409 | `IDEMPOTENCY_CONFLICT` | 同键不同请求体 |
| `InvalidTransition` | 409 | `INVALID_TRANSITION` | 取消已完成任务 |
| `WindowClosed` | 409 | `WINDOW_CLOSED` | 显式要求窗口内执行的提交 |
| `QuotaExceeded` | 429 | `QUOTA_EXCEEDED` | 硬配额、队列深度、单任务上限 |
| 速率限制 | 429 | `RATE_LIMITED` | 提交频率超限 |
| `UpstreamError` | 502 | `UPSTREAM_ERROR` | OIDC/上游依赖失败 |
| 未预期异常 | 500 | `INTERNAL` | 记录堆栈，响应不泄露内部细节 |

`PreemptedError` 是内部信号，不跨 API 边界；若误抛则按 500 处理并告警。

### 4.4 安全与脱敏

- 错误 `message` 面向用户可读；堆栈、SQL、DSN、密钥只进结构化日志（`structlog`）。
- `RequestValidationError` 的 `details` 只保留 `loc`、`type`、`msg`，去除输入原值，防止把
  敏感内容回显。
- 所有响应加安全头：`X-Content-Type-Options: nosniff`、`Cache-Control: no-store`（认证响应）。
- CORS 仅允许 `cors_origins` 白名单；Cookie 认证下改变状态的请求要求 `X-Requested-With`
  头（CSRF 双保险），Bearer 请求不要求。

---

## 5. 请求/响应 Schema 全集

所有 schema 位于 `schemas/`，统一 `model_config = ConfigDict(extra="forbid")`，字符串设上限，
数值设上下界；边界校验必须在入队前完成。

### 5.1 TaskCreate：按 task_type 判别式联合

```python
class TaskEnvelopeFields(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    priority: int = Field(default=50, ge=0, le=100)
    deadline: datetime | None = None
    deadline_kind: Literal["soft", "hard"] = "soft"
    template_id: str | None = None
    template_version: int | None = Field(default=None, ge=1)
    est_cpu: float = Field(default=2.0, gt=0, le=8)
    est_mem_gb: float = Field(default=4.0, gt=0, le=32)
    est_duration_s: int = Field(default=1800, ge=60, le=86400)

class CodeDevParams(BaseModel):
    repo_url: str = Field(pattern=r"^(https://|git@)[^\s]+$", max_length=500)
    ref: str = Field(default="main", max_length=200)
    paths: list[str] = Field(default_factory=list, max_length=200)
    instruction: str = Field(min_length=1, max_length=20000)
    test_command: str | None = Field(default=None, max_length=1000)

class CodeEvalParams(BaseModel):
    repo_url: str
    ref: str = "main"
    eval_suite_uri: str = Field(pattern=r"^s3://tidal-artifacts/", max_length=500)
    command: str = Field(min_length=1, max_length=1000)
    timeout_s: int = Field(default=1800, ge=60, le=86400)

class ReviewParams(BaseModel):
    source_uri: str = Field(pattern=r"^s3://tidal-artifacts/", max_length=500)
    rules: list[str] = Field(min_length=1, max_length=50)
    output_format: Literal["md", "json", "both"] = "both"

class DocParams(BaseModel):
    input_uris: list[str] = Field(min_length=1, max_length=100)
    doc_kind: Literal["prd", "report", "manual", "summary", "other"]
    output_format: Literal["md", "docx", "both"] = "both"
    language: str = Field(default="zh-CN", max_length=20)

class DataParams(BaseModel):
    input_uris: list[str] = Field(min_length=1, max_length=100)
    transform: Literal["dedup", "classify", "aggregate", "extract", "custom"]
    output_format: Literal["jsonl", "csv", "xlsx", "parquet"] = "jsonl"
    read_only: Literal[True] = True

class CodeDevTaskCreate(TaskEnvelopeFields):
    task_type: Literal[TaskType.CODE_DEV]
    params: CodeDevParams
# 同理：CodeEvalTaskCreate / ReviewTaskCreate / DocTaskCreate / DataTaskCreate

TaskCreate = Annotated[
    Union[CodeDevTaskCreate, CodeEvalTaskCreate, ReviewTaskCreate,
          DocTaskCreate, DataTaskCreate],
    Field(discriminator="task_type"),
]
```

补充校验器：`deadline` 必须晚于当前时间（注入时钟，便于测试）；`hard` 截止时间不得早于
`now + est_duration_s`；`input_uris` 必须以 `s3://tidal-artifacts/<tenant_id>/` 开头（防止跨租户
引用）；`paths` 不得包含 `..`；`repo_url` 禁止 `file://`、`ssh://` 以外协议按白名单控制。

模板合并规则：若 `template_id` 存在，读取当前激活版本，用 `defaults` 深合并用户 `params`
（用户值优先），然后按模板 `params_schema` 校验；用户提交的 `task_type` 必须与模板一致，
`est_*` 不得低于模板下限、不得超过 `max_task_*` 硬限。

### 5.2 TenantCreate / TenantUpdate

```python
class TenantQuotaIn(BaseModel):
    max_concurrent: int = Field(default=20, ge=1, le=200)
    daily_cpu_hours: float = Field(default=200.0, gt=0, le=100000)
    daily_tokens: int = Field(default=20_000_000, ge=0, le=10**12)
    weight: float = Field(default=1.0, gt=0, le=100)

class TenantCreate(BaseModel):
    owner_uid: str = Field(min_length=1, max_length=128)
    display_name: str = Field(min_length=1, max_length=200)
    kind: Literal["employee", "team"] = "employee"
    quota: TenantQuotaIn = TenantQuotaIn()

class TenantUpdate(BaseModel):
    display_name: str | None = None
    status: Literal["active", "suspended"] | None = None
    quota: TenantQuotaIn | None = None
```

`namespace` 由服务端派生（`tidal-u-<uid>` / `tidal-t-<team>`），禁止客户端指定，防止命名冲突与
越权；`id` 使用 `uuid4().hex`。

### 5.3 TemplateCreate

```python
class TemplateCreate(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    display_name: str = Field(min_length=1, max_length=200)
    task_type: TaskType
    scope: Literal["team", "personal"] = "team"
    params_schema: dict[str, Any]
    defaults: dict[str, Any] = {}
    artifact_schema: dict[str, Any] | None = None
    checkpoint_unit: Literal["none", "file", "shard", "class", "repo", "day"] = "none"
    est_cpu: float = 2.0
    est_mem_gb: float = 4.0
    est_duration_s: int = 1800
    trust_level: Literal["trusted", "untrusted"] = "untrusted"
```

仅 `platform-admin` 可创建 platform 级模板；`tenant-admin` 可在本租户创建 team 模板；
`employee` 不可创建（个人模板为 P1）。模板更新不原地修改，而是插入 `version+1` 的新行，
旧版本 `is_active=false`，保证历史任务可追溯模板版本。

### 5.4 查询与分页

`GET /tasks?state=&page=&limit=`：`page≥1`，`limit∈[1,200]`，默认 20；`state` 必须是
`TaskState` 枚举；排序固定 `created_at desc, id desc`。`GET /audit?tenant_id=&actor=&action=&from=&to=&page=&limit=`。
所有分页响应 `meta={total,page,limit}`。

---

## 6. 认证：OAuth2 授权码流与开发态 HMAC JWT

> **术语与决策（D-015）**：认证基线是**自研 IdP 的 OAuth2 授权码流 + token introspection/userinfo**，
> 服务间用 `client_credentials`。若 IdP 同时提供 OIDC（ID Token + JWKS），可采用本节 6.2 的 OIDC 增强校验；
> 二者不冲突。文中 `oidc` 配置项与环境变量名为**兼容保留名**，语义以 OAuth2 为准。

### 6.1 主体与 claims

```python
@dataclass(frozen=True)
class Principal:
    uid: str
    tenant_id: str
    role: Literal["employee", "tenant-admin", "platform-admin", "auditor"]
```

JWT claims：`sub=uid`、`tidal:tenant`、`tidal:role`、`iat`、`exp`、`jti`、`iss=tidal-apiserver`、
`aud=tidal`。校验算法白名单：开发态 `HS256`，生产 `RS256`（密钥由 `oidc` 配置或 JWKS 提供）；
校验 `exp/iat/iss/aud`，时钟偏移容忍 30 秒；缺少 `tidal:tenant` 或 `tidal:role` 一律 401。

### 6.2 生产：OAuth2 授权码 + PKCE（OIDC 增强可选）

1. `GET /api/v1/auth/login`：生成 `state`、`nonce`、`code_verifier`（PKCE S256），把
   `{state → {nonce, verifier, redirect_to}}` 写入 Redis（TTL 600s），302 到 IdP
   `authorization_endpoint`，参数含 `response_type=code`、`client_id`、`redirect_uri`、`scope=openid profile email`。
2. `GET /api/v1/auth/callback?code=&state=`：校验 state 存在且一次性删除；用 code + verifier
   调 IdP token endpoint；校验 ID Token 签名（JWKS 缓存，key 轮换自动刷新）、`iss`、`aud`、
   `exp`、`nonce`。
3. 映射身份：`sub` 作为 `uid`；`oidc_role_claim`（默认 `groups`）经配置的角色映射表转换为四种
   平台角色，未命中默认 `employee`；`email/name` 仅用于展示，不入 JWT。
4. 租户解析与自动 provisioning（见 §8），成功后在 JWT 中写入 `tidal:tenant`。
5. 签发会话 JWT：最多 8 小时；设置 `HttpOnly; Secure; SameSite=Lax` Cookie（控制台）并 302
   回 `redirect_to`（必须命中白名单）；同时支持的 API 客户端从 `POST /auth/token` 用一次性
   code 换取 Bearer（可选实现，P1）。
6. 审计 `auth.login`（成功）与 `auth.login_failed`（失败，记录脱敏后的 uid 与原因）。

### 6.3 开发态：HMAC JWT 签发/校验

`POST /api/v1/auth/dev-token` 仅在 `settings.dev_auth=true` 时注册；生产环境该路由不存在
（返回 404）。请求体：

```python
class DevTokenRequest(BaseModel):
    uid: str = Field(min_length=1, max_length=128)
    tenant_id: str | None = None
    role: Literal["employee", "tenant-admin", "platform-admin", "auditor"] = "employee"
```

服务端：若 `tenant_id` 为空，走与 OIDC 相同的 provisioning 逻辑（首次创建租户）；用
`dev_auth_secret` 以 HS256 签发 JWT；返回 `{token, token_type="bearer", expires_in}`。
该端点自身必须校验来源（仅开发环境）、记录审计，且响应 `Cache-Control: no-store`。

### 6.4 认证依赖

```python
async def get_current_user(request: Request) -> Principal:
    token = bearer_token(request) or cookie_token(request)
    if not token: raise AuthError("AUTH_REQUIRED", "missing credentials")
    try: claims = decode_jwt(token, settings)
    except JWTError: raise AuthError("TOKEN_INVALID", "invalid or expired token")
    return Principal(...)
```

- Bearer 优先于 Cookie，二者同时存在时不一致直接 401，防止混淆攻击。
- 认证失败不返回具体签名细节，仅返回统一消息，详细原因写日志。
- 所有认证事件写审计；审计写入失败不得导致登录失败（记录告警），但提交类事件必须与业务同事务。

---

## 7. 授权：RBAC 矩阵

角色单一取值（`tidal:role`），权限按「资源归属 + 角色」判定。`tenant-admin` 只能操作本租户；
`platform-admin` 可跨租户；`auditor` 全局只读；`employee` 只能操作本人任务与本人租户资源。

| 端点 | employee | tenant-admin | platform-admin | auditor |
|---|---|---|---|---|
| `GET /healthz` `/readyz` `/metrics` | 公开 | 公开 | 公开 | 公开 |
| `POST /auth/login` `/auth/callback` `/auth/dev-token` | 公开（限开发/IdP 流程） | 同左 | 同左 | 同左 |
| `GET /auth/me` | 本人 | 本人 | 本人 | 本人 |
| `POST /tasks` | 本人租户 | 本租户 | 任意租户 | 拒绝 |
| `GET /tasks` | 本人任务 | 本租户 | 全部 | 全部只读 |
| `GET /tasks/{id}` | 本人任务 | 本租户 | 全部 | 全部只读 |
| `POST /tasks/{id}/cancel` | 本人任务 | 本租户 | 全部 | 拒绝 |
| `GET /queue/position/{id}` | 本人任务 | 本租户 | 全部 | 全部只读 |
| `GET /tidal/status` | 允许 | 允许 | 允许 | 允许 |
| `GET /templates` | 平台 + 本租户 | 平台 + 本租户 | 全部 | 全部只读 |
| `POST/PUT /templates` | 拒绝 | 本租户 team 模板 | 全部 | 拒绝 |
| `GET /tenants` | 仅本人租户 | 仅本租户 | 全部 | 全部只读 |
| `POST/PUT /tenants` | 拒绝 | 拒绝 | 允许 | 拒绝 |
| `GET /audit` | 仅本人 actor 事件 | 本租户 | 全部 | 全部 |
| `GET /audit/verify` | 拒绝 | 本租户 | 全部 | 全部 |
| `GET /usage/daily` | 本人租户 | 本租户 | 全部 | 全部只读 |
| `POST /mcp`（读写工具） | 本人租户 | 本租户 | 全部 | 仅只读工具 |
| `POST /mcp`（取消工具） | 本人任务 | 本租户 | 全部 | 拒绝 |

实现：`require_roles(*roles)` 依赖只做角色门禁；资源级过滤在 service/repository 查询条件中
强制注入 `tenant_id`/`owner_uid`，禁止「先查全量再过滤」。`platform-admin` 跨租户时必须显式
传 `X-Tenant-Id`，否则默认其自身租户；`X-Tenant-Id` 对非 platform-admin 一律 403。

`auditor` 的只读性由路由注册层面保证：不向其暴露任何 POST/PUT 路由；即使伪造方法也由角色
门禁拒绝。RBAC 矩阵以参数化测试逐格断言（见 §19）。

---

## 8. 租户自动 provisioning

### 8.1 触发条件

首次成功登录（OIDC 回调或 dev-token）后，按以下顺序解析租户：

1. JWT 请求显式指定 `tenant_id` 且存在 → 校验归属（employee 必须是 `owner_uid=uid`）。
2. `TenantRepo.by_owner(uid)` 命中 → 使用该租户。
3. 未命中 → **自动创建**：`Tenant(id=uuid4().hex, owner_uid=uid, display_name=uid, kind="employee",
   namespace=f"tidal-u-{uid}", quota=默认 TenantQuota)`，状态 `provisioning`。
4. 创建成功后写 `outbox_events(topic="tenant.provision_requested", payload={tenant_id, namespace,
   owner_uid, quota})`，由 runner 的 tenant-controller 消费并创建 Namespace/ResourceQuota/
   LimitPolicy/NetworkPolicy/SA；apiserver 不调用 K8s。

### 8.2 幂等与并发

- `tenants(owner_uid) WHERE kind='employee'` 唯一索引；并发首登时第二个请求命中唯一冲突，
  重新 `by_owner` 读取，返回同一租户，不产生重复命名空间。
- provisioning 事件采用 outbox：与租户插入同事务落库，后台发布器至少一次投递；runner 侧按
  `tenant_id` 幂等 reconcile。
- 租户状态：`provisioning → active` 由 runner 回写（通过内部事件/API，不在本 Spec 范围）；
  `suspended` 时提交返回 403 `FORBIDDEN`（管理员操作），查询仍可用。

### 8.3 审计

首次创建写 `tenant.provisioned`；重复登录不重复写 provisioning，仅写 `auth.login`。

---

## 9. 任务提交与幂等（US-002 / US-003）

### 9.1 提交语义

`POST /api/v1/tasks`，body 为 §5.1 的 `TaskCreate`，可选头 `Idempotency-Key`。处理顺序：
认证 → 租户作用域 → schema 校验 → 模板合并 → 硬配额 → 幂等检查 → 构造任务 → 审计 → 入队。

任务初始构造：`state=DRAFT`，立即 `transition(QUEUED)`，`queued_at=now`；`attempts=0`，
`max_attempts=settings.max_attempts`；`id/created_at/updated_at` 由服务端生成（注入时钟）。
`params` 保存**合并并校验后的最终参数**，同时保存 `template_id/template_version` 以便复现。

成功后调用 `QueueRepo.enqueue(QueueEntry(...))`；`enqueue_seq` 由队列实现递增。apiserver 不读取
队列做调度决策，只写入。响应 201 + `TaskRead`。

### 9.2 Idempotency-Key 语义

- 键格式：`^[A-Za-z0-9._:-]{8,128}$`；不合法 → 400 `VALIDATION_ERROR`。
- **作用域**：`(tenant_id, idempotency_key)` 唯一；不同租户使用相同键互不影响。
- 首次请求：保存 `request_fingerprint = sha256(canonical_json(经模板合并前的原始 TaskCreate))`。
- 重放请求（键已存在且指纹一致）：**不创建新任务**，返回原任务，HTTP 200，响应头
  `Idempotent-Replayed: true`；审计写 `task.submit_replayed`（包含原 task_id 与请求 id）。
- 冲突请求（键已存在但指纹不同）：409 `IDEMPOTENCY_CONFLICT`，消息提示「同一幂等键对应不同
  请求体」；**不覆盖**原任务、不产生新任务；审计写 `task.idempotency_conflict`。
- 未提供键：每次创建新任务；不参与唯一索引。
- 键生命周期：随任务保留（审计留存期内不回收）；P1 可加 `expires_at` 清理策略，但不得在
  任务终态前失效。

并发安全：应用层先查后插，同时在 `tasks` 建部分唯一索引兜底；插入冲突时捕获
`IntegrityError`，重查并按下述规则返回重放或冲突。这一路径必须有专门的并发测试。

### 9.3 取消（POST /tasks/{id}/cancel）

- 读取任务 → 归属校验 → `task.transition(CANCELLED, now, reason)`；非法迁移（已终态）返回
  409 `INVALID_TRANSITION`。
- 状态为 `QUEUED`：直接迁移并保存，同时写 `outbox_events(topic="task.cancel_requested")`，
  由 scheduler/runner 清理队列项/Job；apiserver 不调用 K8s。
- 状态为 `ADMITTED/RUNNING/CHECKPOINTED/PREEMPTED`：同样迁移为 `CANCELLED`（契约允许
  `RUNNING→CANCELLED`），发取消事件；runner 负责停 Job 与产物保留。该「先改状态后执行」的
  语义必须在 API 文档中说明。
- 审计 `task.cancelled`，payload 记录原状态、原因、操作者。

---

## 10. 任务模板（templates）

### 10.1 模板是契约，不是表单预设

模板必须包含：任务类型、参数 JSON Schema、默认参数、默认资源、产物 schema、检查点单位、信任级；
缺一不可。模板版本化：更新插入新版本，历史任务始终记录所用版本。

### 10.2 预置 5 类平台模板（seed）

| name | task_type | 关键默认值 | 说明 |
|---|---|---|---|
| `code-dev-default` | code_dev | `est_cpu=2, est_mem_gb=4, est_duration_s=3600, checkpoint_unit=file` | 代码开发/补测/重构 |
| `code-eval-default` | code_eval | `est_cpu=4, est_mem_gb=8, est_duration_s=7200, checkpoint_unit=shard` | 批量评测/静态检查 |
| `review-default` | review | `est_cpu=2, est_mem_gb=4, output_format=both, checkpoint_unit=file` | 代码/文档审查 |
| `doc-default` | doc | `est_cpu=2, est_mem_gb=4, output_format=both, language=zh-CN` | 文档处理/生成 |
| `data-default` | data | `est_cpu=4, est_mem_gb=8, read_only=true, checkpoint_unit=shard` | 数据处理/分析 |

### 10.3 职能岗零代码模板（seed，来自 usecases 共性）

| name | task_type | 业务字段（defaults） | 对应场景 |
|---|---|---|---|
| `prd-structure` | doc | `doc_kind=prd, output_format=both` | PRD 结构化与验收标准初稿 |
| `weekly-report-merge` | doc | `doc_kind=report, output_format=both` | 多项目周报汇总/经营简报 |
| `ticket-classify` | data | `transform=classify, output_format=xlsx` | 工单归类与回复草稿 |
| `contract-diff` | review | `rules=["liability","payment","ip","confidentiality","termination"]` | 合同条款偏离清单 |
| `expense-precheck` | review | `rules=["over_limit","missing_invoice","duplicate","unclear_reason"]` | 报销单合规预审 |
| `doc-link-audit` | review | `rules=["dead_link","anchor","term_consistency"]` | 文档站死链/术语巡检 |

零代码模板只暴露 3–5 个业务字段；资源、RuntimeClass、网络策略、敏感级由模板与租户策略决定，
用户不可覆盖。机密级场景（财务/HR/法务/内审）在 P1 通过模板 `trust_level` 与专属租户扩展，
P0 先保证模板字段与产物格式正确。

### 10.4 模板 API

- `GET /api/v1/templates?task_type=&scope=`：返回当前激活版本；employee 可见 platform + 本租户。
- `GET /api/v1/templates/{id}`：返回指定版本或最新激活版本。
- `POST /api/v1/templates`：创建新模板（权限见矩阵）；`params_schema` 必须是合法 JSON Schema
  子集（type/properties/required/items/enum/minimum/maximum），服务端用 `jsonschema` 校验，
  不接受任意可执行结构。
- `PUT /api/v1/templates/{id}`：语义为「发布新版本」，`version+1`，旧版本失活；不物理更新。
- 审计 `template.created` / `template.version_published`。

---

## 11. 配额执行（US-018）

### 11.1 两类配额

| 类型 | 指标来源 | 超限行为 | 用户可见 |
|---|---|---|---|
| 软配额 | 当日 `daily_cpu_hours`、`daily_tokens` 聚合 | **仍然入队**；有效优先级扣 `soft_priority_penalty`（不低于 0） | 响应头 `X-Tidal-Quota-State: soft_exceeded`；审计事件 |
| 硬配额 | 租户状态、提交速率、队列深度、单任务资源 | HTTP 429（速率用 `RATE_LIMITED`，其余 `QUOTA_EXCEEDED`） | 信封 `error.code` 与可读消息 |

硬配额的具体阈值（均可配置）：`submit_rate_per_min=10`（Redis 令牌桶/分钟窗口）、
`max_queue_depth_per_tenant=1000`（`QueueRepo.depth()`）、`max_task_cpu=8`、
`max_task_mem_gb=32`、租户 `status != active`（403 `FORBIDDEN`）。

### 11.2 软配额判定

提交前查询 `UsageRepo.daily_totals(tenant_id, today)`：

- `cpu_used >= daily_cpu_hours` 或 `tokens_used >= daily_tokens` → 标记软超限；
- 任务照常创建，`priority` 使用 `max(0, priority - soft_priority_penalty)`，并在任务 `params`
  之外不写额外字段（避免污染业务参数）；状态头与审计承载提示；
- 审计 `quota.soft_exceeded`，payload 含指标、配额、当前用量、task_id。
- 软配额**不拒绝**是产品硬要求：潮汐平台的核心价值是「排队等窗口」，拒绝会破坏批量提交体验。

设计取舍：`TenantQuota.max_concurrent` 是运行并发上限，由 scheduler/Kueue 执行，apiserver
不在提交时拒绝；apiserver 只用它做展示与提示，避免双重准入。

### 11.3 日用量聚合

`GET /api/v1/usage/daily?tenant_id=&from=&to=`：

- employee 只能看本人租户；tenant-admin 本租户；platform-admin/auditor 任意。
- 返回按天聚合：`date, tenant_id, task_count, succeeded, failed, success_rate, tokens_in,
  tokens_out, cpu_hours, cost_estimate`。
- `task_count/succeeded/failed` 来源 `tasks.finished_at` 与最终状态；token/CPU 来源
  `usage_records` 求和；`success_rate = succeeded / task_count`（分母为 0 时返回 0，不抛错）。
- 单次查询范围默认最近 30 天，最长 366 天；超出返回 400。

Redis 限流实现：键 `rl:submit:{tenant_id}:{epoch_minute}`，`INCR + EXPIRE 70s`；Redis 不可用时
**降级放行**并置指标 `tidal_ratelimit_degraded_total`，因为硬配额仍有 DB 计数兜底；认证绝不降级。

---

## 12. 审计哈希链（US-019）

### 12.1 记录结构

```python
class AuditEntry(BaseModel):        # frozen
    seq: int
    ts: datetime                    # UTC，毫秒精度
    tenant_id: str | None
    actor: str                      # uid / "system:scheduler"
    action: str                     # 见 12.5
    resource_type: str              # task/template/tenant/auth/tool
    resource_id: str | None
    payload: dict[str, Any]         # 脱敏白名单字段
    payload_hash: str               # sha256(canonical_json(payload))
    prev_hash: str
    hash: str                       # sha256(prev_hash + "|" + canonical(content))
    request_id: str
    ip: str | None
```

`content` 固定为 `{seq, ts, tenant_id, actor, action, resource_type, resource_id, payload_hash,
request_id, ip}`，不包含 `payload` 原文，保证「删除 payload 后链仍可验证」。

### 12.2 规范化（必须可复现）

- JSON：`sort_keys=True, separators=(",", ":"), ensure_ascii=True`。
- 时间：UTC ISO8601，固定毫秒 `2026-11-22T12:00:00.000Z`。
- 数值：整数原样；浮点一律转字符串（固定 6 位小数），禁止 `1.0`/`1` 在不同序列化器下漂移。
- 布尔/null 原样；禁止 NaN/Infinity。

### 12.3 追加算法（同一事务，串行化）

```text
BEGIN
  SELECT last_seq, last_hash FROM audit_chain_head WHERE id = 1 FOR UPDATE
  seq = last_seq + 1
  content = {...}
  hash = sha256((last_hash + "|" + canonical_json(content)).encode()).hexdigest()
  INSERT INTO audit_entries (...seq, prev_hash=last_hash, hash...)
  UPDATE audit_chain_head SET last_seq=seq, last_hash=hash WHERE id=1
COMMIT
```

链头行锁把追加串行化；峰值约 1.7 任务/秒、每任务约 20 条事件（research/04），PG 完全承受。
提交/取消/配置变更等关键事件与业务写入同事务，保证「业务成功必有审计」；登录/工具调用等
独立事件单独事务。若审计写入失败，关键业务事务回滚（不能出现无审计的提交）；登录失败仅告警。

不可变性：`audit_entries` 上建 `BEFORE UPDATE OR DELETE` 触发器直接 `RAISE EXCEPTION`；
应用角色 `REVOKE UPDATE, DELETE, TRUNCATE`；应用层不提供更新/删除接口。

### 12.4 查询与校验

- `GET /api/v1/audit?tenant_id=&actor=&action=&from=&to=&page=&limit=`：按角色注入过滤条件，
  排序 `seq desc`；返回 `AuditEntryRead`（`payload` 按角色脱敏，employee 不见他人数据）。
- `GET /api/v1/audit/verify?from_seq=&to_seq=`：顺序重算每个条目的 `hash` 与 `prev_hash`，
  并检查 seq 连续与链头一致；返回
  `{valid: bool, checked: int, first_break_seq: int | null, head_hash: str}`。
- 校验只读、不修复；篡改一条应能在一次扫描内定位断点（对应 research/04 验收口径）。

### 12.5 覆盖事件清单

| action | 触发点 | 关键 payload 字段 |
|---|---|---|
| `auth.login` | 登录成功 | uid, method(oidc/dev), ip |
| `auth.login_failed` | 登录失败 | uid_attempt, reason（脱敏） |
| `tenant.provisioned` | 首次登录自动建租户 | tenant_id, namespace |
| `task.submitted` | 提交成功 | task_id, task_type, template_id/version, priority |
| `task.submit_replayed` | 幂等重放 | task_id, idempotency_key_hash |
| `task.idempotency_conflict` | 同键异体 | key_hash, request_id |
| `task.cancelled` | 取消 | task_id, from_state, reason |
| `task.priority_changed` | 调整优先级（P1） | task_id, old, new |
| `task.preempted` | runner 回写抢占 | task_id, checkpoint_step |
| `template.created` | 创建模板 | template_id, name, task_type |
| `template.version_published` | 发布新版本 | template_id, version |
| `tenant.updated` | 修改租户/配额 | tenant_id, changed_fields |
| `config.changed` | 平台配置变更 | key, old_hash, new_hash |
| `tool.invoked` | MCP 工具调用 | tool, params_hash, result_code |
| `quota.soft_exceeded` | 软配额超限 | metric, quota, used |
| `quota.rejected` | 硬配额拒绝 | reason, limit, observed |
| `ratelimit.degraded` | Redis 限流不可用 | tenant_id |

---

## 13. 计费 showback（US-018）

### 13.1 计量口径

- CPU：`max(request, usage)` 按秒积分折算 CPU·h（与 research/04 一致，防止「申请了不用」失真）；
  runner 每 15 秒采样，任务结束时以 `UsageRepo.record(source="runner")` 写入最终值。
- Token：model-gateway 逐请求计量后写入 `UsageRepo.record(source="model_gateway")`；apiserver
  不信任 Agent 自报。
- 任务数/成功率：来自 `tasks` 终态，不重复计量。

### 13.2 报表

`GET /api/v1/usage/daily?format=json|csv`：

- JSON：信封 + `data=[UsageDailyRow]`，`meta` 分页（若按天范围较大）。
- CSV：`Content-Type: text/csv; charset=utf-8`，`Content-Disposition: attachment;
  filename="tidal-usage-<tenant>-<from>-<to>.csv"`，UTF-8 BOM 便于 Excel；**不套信封**。
  列固定：`date,tenant_id,task_count,succeeded,failed,success_rate,tokens_in,tokens_out,
  cpu_hours,cost_estimate`。
- `cost_estimate = cpu_hours * settings.cost_cpu_hour + (tokens_in+tokens_out)/1000 *
  settings.cost_per_1k_tokens`；单价默认为 0（纯 showback），部署时配置内部转移价。
- 报表为只读、可重复生成；不落库缓存，避免与计量数据不一致。

---

## 14. PostgreSQL DDL

> 迁移文件建议置于 `platform/services/apiserver/migrations/`（Alembic），与 scheduler 共享
> `tasks/queue` 的迁移需在合并时评审；本 Spec 完整定义 tenants/templates/audit/usage 四表。

### 14.1 tenants

```sql
CREATE TABLE tenants (
    id               TEXT PRIMARY KEY,
    owner_uid        TEXT NOT NULL,
    display_name     TEXT NOT NULL,
    kind             TEXT NOT NULL DEFAULT 'employee'
                     CHECK (kind IN ('employee','team')),
    namespace        TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL DEFAULT 'provisioning'
                     CHECK (status IN ('provisioning','active','suspended','deleted')),
    max_concurrent   INTEGER NOT NULL DEFAULT 20 CHECK (max_concurrent > 0),
    daily_cpu_hours  DOUBLE PRECISION NOT NULL DEFAULT 200.0 CHECK (daily_cpu_hours > 0),
    daily_tokens     BIGINT NOT NULL DEFAULT 20000000 CHECK (daily_tokens >= 0),
    weight           DOUBLE PRECISION NOT NULL DEFAULT 1.0 CHECK (weight > 0),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_tenants_employee_owner
    ON tenants (owner_uid) WHERE kind = 'employee';
CREATE INDEX ix_tenants_status ON tenants (status);
CREATE INDEX ix_tenants_namespace ON tenants (namespace);
```

### 14.2 templates

```sql
CREATE TABLE templates (
    id               TEXT PRIMARY KEY,
    scope            TEXT NOT NULL CHECK (scope IN ('platform','team','personal')),
    tenant_id        TEXT REFERENCES tenants(id) ON DELETE CASCADE,
    name             TEXT NOT NULL,
    display_name     TEXT NOT NULL,
    task_type        TEXT NOT NULL
                     CHECK (task_type IN ('code_dev','code_eval','review','doc','data')),
    version          INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    params_schema    JSONB NOT NULL,
    defaults         JSONB NOT NULL DEFAULT '{}'::jsonb,
    artifact_schema  JSONB,
    checkpoint_unit  TEXT NOT NULL DEFAULT 'none',
    est_cpu          DOUBLE PRECISION NOT NULL DEFAULT 2.0,
    est_mem_gb       DOUBLE PRECISION NOT NULL DEFAULT 4.0,
    est_duration_s   INTEGER NOT NULL DEFAULT 1800,
    trust_level      TEXT NOT NULL DEFAULT 'untrusted'
                     CHECK (trust_level IN ('trusted','untrusted')),
    is_active        BOOLEAN NOT NULL DEFAULT TRUE,
    created_by       TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((scope = 'platform' AND tenant_id IS NULL)
        OR (scope <> 'platform' AND tenant_id IS NOT NULL))
);
CREATE UNIQUE INDEX uq_templates_scope_name_version
    ON templates (scope, COALESCE(tenant_id, ''), name, version);
CREATE INDEX ix_templates_task_type_active ON templates (task_type, is_active);
```

### 14.3 audit_entries 与链头

```sql
CREATE TABLE audit_entries (
    seq           BIGSERIAL PRIMARY KEY,
    ts            TIMESTAMPTZ NOT NULL,
    tenant_id     TEXT,
    actor         TEXT NOT NULL,
    action        TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id   TEXT,
    payload       JSONB NOT NULL DEFAULT '{}'::jsonb,
    payload_hash  TEXT NOT NULL,
    prev_hash     TEXT NOT NULL,
    hash          TEXT NOT NULL UNIQUE,
    request_id    TEXT NOT NULL,
    ip            INET,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ix_audit_tenant_ts ON audit_entries (tenant_id, ts DESC);
CREATE INDEX ix_audit_actor_ts  ON audit_entries (actor, ts DESC);
CREATE INDEX ix_audit_action_ts ON audit_entries (action, ts DESC);

CREATE TABLE audit_chain_head (
    id        SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    last_seq  BIGINT NOT NULL DEFAULT 0,
    last_hash TEXT NOT NULL DEFAULT ''
);
INSERT INTO audit_chain_head (id, last_seq, last_hash) VALUES (1, 0, '')
ON CONFLICT (id) DO NOTHING;

CREATE OR REPLACE FUNCTION forbid_audit_mutation() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_entries is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_audit_no_update_delete
    BEFORE UPDATE OR DELETE ON audit_entries
    FOR EACH ROW EXECUTE FUNCTION forbid_audit_mutation();

REVOKE UPDATE, DELETE, TRUNCATE ON audit_entries FROM tidal_app;
```

### 14.4 usage_records

```sql
CREATE TABLE usage_records (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       TEXT NOT NULL REFERENCES tenants(id),
    task_id         TEXT NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('runner','model_gateway')),
    day             DATE NOT NULL,
    tokens_in       BIGINT NOT NULL DEFAULT 0 CHECK (tokens_in >= 0),
    tokens_out      BIGINT NOT NULL DEFAULT 0 CHECK (tokens_out >= 0),
    cpu_seconds     DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (cpu_seconds >= 0),
    mem_gib_seconds DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (mem_gib_seconds >= 0),
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (task_id, source, day)
);
CREATE INDEX ix_usage_tenant_day ON usage_records (tenant_id, day);
CREATE INDEX ix_usage_day ON usage_records (day);
```

写入使用 `INSERT ... ON CONFLICT (task_id, source, day) DO UPDATE SET tokens_in =
GREATEST(usage_records.tokens_in, EXCLUDED.tokens_in), ...`，保证上报幂等且不回退。

### 14.5 共享表与 outbox（apiserver 只写必要字段）

```sql
-- tasks：字段以契约 §2 Task 为准；apiserver 仅创建 DRAFT→QUEUED 并更新取消
CREATE UNIQUE INDEX uq_tasks_idempotency
    ON tasks (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX ix_tasks_tenant_state ON tasks (tenant_id, state);
CREATE INDEX ix_tasks_state_queued  ON tasks (state, queued_at);

-- outbox_events：租户 provisioning 与取消事件，至少一次投递
CREATE TABLE outbox_events (
    id           BIGSERIAL PRIMARY KEY,
    topic        TEXT NOT NULL,
    tenant_id    TEXT,
    payload      JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ
);
CREATE INDEX ix_outbox_unpublished ON outbox_events (created_at)
    WHERE published_at IS NULL;
```

### 14.6 索引与容量说明

任务表万级行、审计表每日 20 万行、用量表与任务同量级；上述索引均为窄索引，写入开销可控。
审计表按 `ts` 分区（P1，月分区）与每日 Merkle 锚定是后续扩展，不阻塞 P0。

---

## 15. 与 scheduler / runner 的边界

| 动作 | apiserver | scheduler | runner |
|---|---|---|---|
| 任务创建 | 写 `DRAFT→QUEUED`，入队列，发事件 | 只读 | 不参与 |
| 出队/准入 | 绝不 | `SKIP LOCKED` 批量出队、DRF/EDF | 不参与 |
| 状态推进 | 只允许创建与取消 | ADMITTED/QUEUED 回退 | RUNNING/终态回写 |
| K8s 操作 | 禁止 | 禁止（委托 runner） | Job 渲染/下发/删除 |
| 租户 provisioning | 写 Tenant + outbox 事件 | 不参与 | tenant-controller 消费并建资源 |
| 队列位置 | 只读 `QueueRepo.position` | 维护 | 不参与 |
| 潮汐状态 | 只读 Redis 快照 | 写窗口/深度 | 不参与 |
| 审计 | 写自身事件 | 写抢占/准入事件 | 写执行/检查点事件 |

关键约定：

1. **单向数据流**：apiserver → PG/Redis/outbox → scheduler/runner；不存在 apiserver 直接调用
   scheduler/runner 的同步 RPC，避免控制面级联故障。
2. **事件契约**：`task.submitted`、`task.cancel_requested`、`tenant.provision_requested` 的
   payload 带 `tenant_id`、`task_id/tenant_id`、`request_id`、`occurred_at`；消费方必须幂等。
3. **取消的竞态**：apiserver 先改状态再发事件；scheduler 出队时重新读状态，若已 `CANCELLED`
   则跳过；runner 接 Job 前也复查，保证「取消后不再启动」。
4. **状态回写冲突**：runner 回写终态时若发现状态已 `CANCELLED`，保留 `CANCELLED` 并记录
   `result_uri`，不得覆盖为用户不可见的成功。
5. **不越权**：apiserver 不读写 `queue_entries` 以外的调度内部表；`tasks` 的终态字段只由
   runner 写，apiserver 更新时使用乐观锁并只改允许字段（避免覆盖 attempts/usage）。

---

## 16. 路由总表

| 方法 | 路径 | 认证 | 成功码 | 说明 |
|---|---|---|---|---|
| GET | `/healthz` | 无 | 200 | 进程存活（非信封） |
| GET | `/readyz` | 无 | 200/503 | PG/Redis 依赖检查（非信封） |
| GET | `/metrics` | 无（集群内） | 200 | Prometheus（非信封） |
| GET | `/api/v1/auth/login` | 无 | 302 | OIDC 授权跳转 |
| GET | `/api/v1/auth/callback` | 无 | 302 | 回调、签发 Cookie |
| POST | `/api/v1/auth/dev-token` | 仅开发 | 200 | 签发 HMAC JWT |
| GET | `/api/v1/auth/me` | 是 | 200 | 当前主体与租户 |
| POST | `/api/v1/tasks` | 是 | 201/200 | 提交；`Idempotency-Key` 可选 |
| GET | `/api/v1/tasks` | 是 | 200 | 列表分页 |
| GET | `/api/v1/tasks/{id}` | 是 | 200 | 详情 |
| POST | `/api/v1/tasks/{id}/cancel` | 是 | 200 | 取消 |
| GET | `/api/v1/queue/position/{task_id}` | 是 | 200 | 排队位置 |
| GET | `/api/v1/tidal/status` | 是 | 200 | 窗口/headroom/队列深度快照 |
| GET | `/api/v1/tenants` | 是 | 200 | 租户列表/详情 |
| POST | `/api/v1/tenants` | platform-admin | 201 | 创建租户 |
| PUT | `/api/v1/tenants/{id}` | platform-admin | 200 | 更新配额/状态 |
| GET | `/api/v1/templates` | 是 | 200 | 模板列表 |
| POST | `/api/v1/templates` | tenant/platform-admin | 201 | 创建 |
| PUT | `/api/v1/templates/{id}` | tenant/platform-admin | 200 | 发布新版本 |
| GET | `/api/v1/audit` | 是 | 200 | 审计查询 |
| GET | `/api/v1/audit/verify` | 是 | 200 | 链校验 |
| GET | `/api/v1/usage/daily` | 是 | 200 | 日用量（json/csv） |
| POST | `/mcp` | 是 | 200 | MCP JSON-RPC（5 个工具） |

`/api/v1/tidal/status` 的实现：从 Redis 读 watchdog/scheduler 写入的 `HeadroomSnapshot` 快照
（键 `tidal:status:latest`），合并 `QueueRepo.depth()` 与 `QueueRepo.position`；快照缺失时返回
`data=null` 与 `meta.warning`（不伪造数据），HTTP 仍 200。

`/mcp` 工具：`tidal_submit_task`、`tidal_list_tasks`、`tidal_get_task`、`tidal_cancel_task`、
`tidal_queue_status`。JSON-RPC 2.0，streamable HTTP；认证与 RBAC 复用依赖；每次调用写
`tool.invoked` 审计（参数只存哈希）；工具名与参数 schema 做白名单校验，禁止任意方法转发。

---

## 17. 可观测性与健康检查

- `/healthz`：仅检查事件循环存活，返回 `{"status":"ok"}`。
- `/readyz`：1 秒超时检查 PG（`SELECT 1`）与 Redis（`PING`）；失败返回 503 与
  `{"status":"degraded","checks":{...}}`；k8s 探针使用原始 JSON，不走信封。
- `/metrics`：`tidal_api_requests_total`、`tidal_api_request_duration_seconds`、
  `tidal_api_errors_total{code}`、`tidal_submit_total{result}`、`tidal_ratelimit_degraded_total`。
- 结构化日志（structlog）：`request_id`、`uid`、`tenant_id`、`route`、`status`、`code`、
  `duration_ms`；**禁止**记录 Authorization、Cookie、完整 params（只记 task_id 与类型）。
- 审计写入延迟与链头锁等待时间作为指标，超过阈值告警（research/04 R5）。

---

## 18. TDD 任务分解（任务卡）

执行纪律：每张卡先提交**失败测试**（RED，CI 必须能复现失败原因），再提交最小实现（GREEN），
最后重构；一张卡一个可评审 commit。测试统一放在 `platform/tests/unit/apiserver/`，使用
`pytest-asyncio(auto)`、`httpx.AsyncClient(transport=ASGITransport(app=create_app(...)))`、
内存 Repository 与固定时钟（禁止 `sleep` 与真实网络）。卡片按依赖顺序执行。

### T-01 应用工厂、配置与健康检查（US-001 基础）
- 先写测试：`test_health.py` 断言 `/healthz` 200、`/readyz` 依赖全部正常时 200、依赖失败时 503；
  `create_app` 使用注入的 `RepoBundle` 与测试 Settings，不读取环境变量。
- 最小实现：`app.py`、`settings.py`、`deps.py`、`routers/health.py`、`main.py`。
- 验收：不启动 uvicorn 即可构造 app；两次 `create_app` 状态互不污染；`/metrics` 输出
  Prometheus 文本且可被解析。

### T-02 统一信封中间件与异常映射
- 先写测试（重点）：`test_envelope.py` 覆盖成功、分页、204、CSV 旁路、已信封不二次包装、
  `/healthz` 旁路；`test_error_mapping.py` 用参数化覆盖 §4.3 每一行，断言 HTTP 状态码与
  `error.code` 精确匹配。
- 最小实现：`middleware.py`、`error_mapping.py`、`envelopes.py`；注册
  `RequestValidationError` 处理器并脱敏 `details`。
- 验收：任何未捕获异常都返回 `INTERNAL` 且不泄露堆栈；响应头含 `X-Request-ID`；
  嵌套信封回归测试通过。

### T-03 Schema 全集与判别式校验（US-002）
- 先写测试：`test_task_schema.py` 对 5 种 `task_type` 各写合法/非法样例，断言缺字段、错类型、
  越界、未知字段（extra=forbid）均 400；`input_uris` 跨租户引用被拒；`deadline` 过去时间被拒；
  `deadline_kind=hard` 且过短被拒。
- 最小实现：`schemas/tasks.py`、`schemas/tenants.py`、`schemas/templates.py`、`schemas/common.py`。
- 验收：判别式联合错误信息能定位到具体分支（`task_type` 决定 params 类型）；所有 schema
  `model_json_schema()` 可生成，供控制台表单复用。

### T-04 开发态 HMAC JWT 与认证依赖（US-001）
- 先写测试：`test_auth_dev.py` 覆盖签发、正确 Bearer 通过、过期/坏签名/缺 claim 返回 401、
  `dev_auth=false` 时端点 404、Cookie 与 Bearer 冲突 401；伪造 `alg=none` 被拒。
- 最小实现：`auth/jwt.py`、`auth/deps.py`、`routers/auth.py` 的 dev-token 与 `/auth/me`。
- 验收：JWT 只含契约 claims；算法白名单固定；令牌 TTL 可从 Settings 覆盖；签发与校验均写审计。

### T-05 OIDC 授权码流与 PKCE（US-001）
- 先写测试：`test_auth_oidc.py` 用 fake IdP（httpx MockTransport）覆盖 state 一次性、nonce 校验、
  PKCE verifier 传递、ID Token iss/aud/exp 校验失败、JWKS key 轮换后重取、回调后自动 provisioning。
- 最小实现：`auth/oidc.py`；Redis state 存储通过 `CachePort` 注入内存实现。
- 验收：重复 state 被拒；回调 `redirect_to` 必须命中白名单；登录成功/失败事件均入审计；
  IdP 错误映射为 502 `UPSTREAM_ERROR` 而非 500。

### T-06 RBAC 矩阵（US-001 横切）
- 先写测试（重点）：`test_rbac_matrix.py` 用参数化逐格断言 §7 矩阵：角色 × 端点 × 资源归属，
  期望 200/201/403/404；重点验证 employee 跨租户、auditor 调写接口、tenant-admin 越租户、
  platform-admin 不带 `X-Tenant-Id` 的默认行为。
- 最小实现：`require_roles`、`tenant_scope` 依赖；查询层强制租户过滤。
- 验收：矩阵每一格都有测试；403 不泄露资源是否存在（跨租户返回 404 或 403 保持统一策略，
  本 Spec 采用 404 防止枚举，跨角色拒绝用 403）。

### T-07 租户自动 provisioning（US-001）
- 先写测试（重点）：`test_tenant_provisioning.py` 覆盖首次登录建租户、第二次登录复用、
  `asyncio.gather` 并发首登只建一条、outbox 事件恰好一次、namespace 派生正确、默认配额正确。
- 最小实现：`tenant_service.ensure_for_principal()`；`TenantRepo` 内存实现模拟唯一冲突。
- 验收：租户状态初始为 `provisioning`；事件 payload 含 tenant_id/namespace/quota；审计
  `tenant.provisioned` 一条。

### T-08 模板仓储、版本与 seed（US-002）
- 先写测试：`test_templates.py` 覆盖 5 个平台模板与 6 个零代码模板 seed 幂等；创建/更新产生
  新版本且旧版失活；`params_schema` 非法 JSON Schema 被拒；team 模板租户隔离；平台模板只读。
- 最小实现：`template_service.py`、`routers/templates.py`、seed 脚本（应用启动可选执行）。
- 验收：seed 可重复执行不产生重复版本；历史任务能按 `template_id+version` 还原参数默认值；
  更新模板写审计。

### T-09 任务提交主链路（US-002）
- 先写测试（重点）：`test_task_submit.py` 覆盖 201 信封、任务字段完整、状态为 `QUEUED`、
  队列项写入、`task.submitted` 审计与 outbox 同事务、模板默认值合并、服务端字段不可伪造
  （type=employee 提交 platform-admin 字段被忽略/拒绝）。
- 最小实现：`task_service.submit()`、`routers/tasks.py` 的 POST。
- 验收：不调用任何 K8s 客户端（测试断言依赖中无 K8s 适配器）；提交失败时任务、队列、审计
  全部回滚；响应 `data` 与后续 `GET /tasks/{id}` 一致。

### T-10 幂等提交（US-003，重点）
- 先写测试（重点）：`test_idempotency.py` 覆盖同键同体重放返回 200 + 原 task_id + 响应头；
  同键异体 409 `IDEMPOTENCY_CONFLICT`；不同租户同键互不影响；非法键 400；无键创建两条；
  `asyncio.gather` 并发同键只落一条任务且至多一个 201。
- 最小实现：唯一索引冲突处理、指纹计算（提交前原始 body 的 canonical hash）、重放分支。
- 验收：重放不重复写队列/审计提交事件（改写 `task.submit_replayed`）；冲突不修改原任务；
  并发测试在内存实现中以锁模拟唯一约束，在 PG 集成中由约束兜底。

### T-11 任务查询、详情与取消（US-002/US-003）
- 先写测试：`test_task_query_cancel.py` 覆盖分页 meta、state 过滤、员工只见本人、取消
  QUEUED/RUNNING/终态（409）、取消写审计与 outbox、详情含排队位置。
- 最小实现：`GET /tasks`、`GET /tasks/{id}`、`POST /tasks/{id}/cancel`、`QueueRepo.position`。
- 验收：终态任务取消返回 `INVALID_TRANSITION`；取消事件 payload 含 from_state；分页边界
  `limit=200` 与 `limit=201` 分别通过/400。

### T-12 配额软/硬执行（US-018，重点）
- 先写测试（重点）：`test_quota.py` 覆盖软配额超限仍 201、优先级扣减、响应头与审计；硬配额
  速率超限 429 `RATE_LIMITED`、队列深度超限 429 `QUOTA_EXCEEDED`、单任务 CPU/内存超限 429、
  租户 suspended 403；Redis 不可用降级放行并置指标。
- 最小实现：`quota_service.py`；`CachePort` 内存实现模拟令牌桶。
- 验收：软配额绝不返回 4xx；硬配额错误码与 §4.3 一致；硬拒绝写 `quota.rejected` 审计；
  限额全部来自 Settings，无魔法数。

### T-13 用量日聚合与 CSV（US-018）
- 先写测试：`test_usage_report.py` 覆盖按天聚合、成功率分母为 0、跨租户拒绝、日期范围超限
  400、`format=csv` 的 Content-Type/列顺序/BOM/不套信封、`format=json` 的分页 meta。
- 最小实现：`usage_service.py`、`routers/usage.py`。
- 验收：CPU·h 与 token 口径与 §13.1 一致；单价来自 Settings；CSV 可被标准 csv reader 解析；
  审计数据不因报表读取被修改。

### T-14 审计哈希链追加与查询（US-019，重点）
- 先写测试（重点）：`test_audit_chain.py` 覆盖首条 `prev_hash=""`、连续 N 条链可重算、
  canonical JSON 对 key 顺序/时间/浮点稳定、并发追加 seq 连续、查询分页与角色过滤、
  payload 脱敏。
- 最小实现：`services/canonical.py`、`audit_service.append/query`、`POST` 路径接入。
- 验收：同样内容重复计算得到相同 hash；链头与最后一条一致；employee 查询只返回本人 actor；
  auditor 可查全量但不能写。

### T-15 审计链校验与不可变（US-019，重点）
- 先写测试（重点）：`test_audit_verify.py` 覆盖完整链 valid、篡改 payload/hash/prev_hash 后
  `first_break_seq` 精确、seq 缺口检测、链头不一致检测；数据库层测试（内存实现模拟）更新/
  删除被拒绝；接口无 UPDATE/DELETE 路由。
- 最小实现：`GET /audit/verify`、`AuditRepo.verify_range()`；PG 触发器随迁移交付。
- 验收：篡改一条能在一次扫描内定位；verify 为只读；校验结果不缓存；1000 条链校验在单测
  中 <1s（内存）。

### T-16 租户管理 API（US-001/US-018）
- 先写测试：`test_tenants.py` 覆盖 platform-admin 创建/更新、tenant-admin 只读本租户、
  employee 只见本人租户、配额更新生效、namespace 不可客户端指定、`owner_uid` 唯一冲突 409。
- 最小实现：`routers/tenants.py`、`tenant_service.py` 管理方法。
- 验收：创建租户不自动 provisioning K8s（只写 outbox）；更新写 `tenant.updated` 审计；
  配额边界值与 §5.2 一致。

### T-17 潮汐状态、队列位置与平台 MCP（US-001/US-022 接入）
- 先写测试：`test_tidal_status.py` 覆盖快照存在/缺失（缺失返回 null 不伪造）、队列深度合并、
  position 越权拒绝；`test_mcp.py` 覆盖 5 个工具成功、未知工具/非法参数错误、auditor 只读、
  `tool.invoked` 审计含参数哈希。
- 最小实现：`routers/tidal_status.py`、`routers/mcp.py`、JSON-RPC 分发器。
- 验收：`GET /tidal/status` 只读 Redis/队列，不调用 watchdog；MCP 复用同一认证与 RBAC；
  工具调用不绕过配额与幂等（`tidal_submit_task` 内部调用同一 service）。

### T-18 回归、契约与覆盖率门禁（横切）
- 先写测试：补充边界与错误路径，运行全量；CI 执行
  `pytest tests/unit/apiserver --cov=services/apiserver --cov-fail-under=80`。
- 最小实现：修复缺口、抽取重复 fixture、确保单文件 <800 行、函数 <50 行。
- 验收：全量测试通过；`services/apiserver` 覆盖率 ≥80%，`middleware/error_mapping/audit/
  quota/idempotency` ≥90%；无网络、无真实时钟、无环境变量依赖；`ruff` 无告警。

---

## 19. 测试策略与覆盖重点

### 19.1 测试夹具

- `conftest.py`：`fixed_clock`（返回可推进的 UTC 时间）、`memory_bundle()`（实现所有 Protocol）、
  `app`（`create_app(TEST_SETTINGS, bundle)`）、`client`（`AsyncClient(ASGITransport(app))`）、
  `auth_headers(role, uid, tenant)`（直接签发测试 JWT，不经过 dev-token 端点）。
- 内存 Repository 必须与 PG 适配器语义一致：唯一约束、乐观锁、事务回滚、分页排序；差异点
  在集成测试中单独覆盖，不在单元测试中放水。
- 禁止对内部函数做过度 mock：优先通过 HTTP 边界断言行为（信封、状态码、审计、队列）。

### 19.2 重点测试对象（必须逐项存在）

| 对象 | 测试文件 | 断言要点 |
|---|---|---|
| RBAC 矩阵 | `test_rbac_matrix.py` | 角色 × 端点 × 归属逐格；跨租户不可枚举 |
| 幂等 | `test_idempotency.py` | 同键同体/异体/并发/跨租户/非法键 |
| 哈希链 | `test_audit_chain.py`、`test_audit_verify.py` | 可复现、可重算、篡改定位、只增不改 |
| 信封/错误 | `test_envelope.py`、`test_error_mapping.py` | 每类错误码、非二次包装、旁路 |
| 软/硬配额 | `test_quota.py` | 软不拒绝、硬 429、错误码 |
| 模板校验 | `test_templates.py`、`test_task_schema.py` | 判别式、JSON Schema、版本 |
| 用量报表 | `test_usage_report.py` | 口径、成功率为零、CSV |

### 19.3 禁止的测试反模式

- 用真实 PG/Redis 跑单元测试（集成测试另立 Spec，可用 Docker，无 Docker 自动 skip）。
- 断言具体错误消息全文（易碎）；只断言 `code` 与 HTTP 状态。
- `sleep` 等待异步；一律用时钟注入与确定性调度。
- 只测 happy path；每个端点至少覆盖成功、鉴权失败、参数失败、越权四类。

---

## 20. 完成定义（DoD）

- [ ] 五个故事的全部验收标准在单元测试中有对应断言。
- [ ] 统一信封与错误映射表 100% 覆盖；无路由手写信封。
- [ ] RBAC 矩阵逐格测试通过；跨租户访问全部被阻断。
- [ ] 幂等：同键同体重放、同键异体 409、并发单条，均有测试。
- [ ] 审计：所有覆盖事件均产生记录；链可校验；篡改可定位；无更新/删除路径。
- [ ] 配额：软配额不拒绝且留痕；硬配额 429 且错误码正确。
- [ ] `usage/daily` 的 JSON 与 CSV 均可用于 showback；CSV 列稳定。
- [ ] PG DDL 可在空库一次迁移成功；索引与唯一约束存在；审计触发器生效。
- [ ] `services/apiserver` 覆盖率 ≥80%，关键模块 ≥90%；`ruff` 通过。
- [ ] 配置无硬编码；所有阈值可由环境变量覆盖；生产默认关闭 dev-token。
- [ ] 与 scheduler/runner 边界无越权调用；提交链路无 K8s 依赖。
- [ ] 结构化日志不泄露令牌、Cookie、完整参数。

---

## 21. 风险与未决问题

| ID | 风险 | 影响 | 缓解 |
|---|---|---|---|
| A-R1 | 审计链头行锁在极端并发下排队 | 提交延迟上升 | 峰值仅 ~1.7 任务/秒；P1 引入 outbox 异步批量上链；监控锁等待 |
| A-R2 | 幂等「先查后插」竞态 | 重复任务 | 数据库部分唯一索引兜底 + IntegrityError 重查；并发测试必过 |
| A-R3 | OIDC 密钥轮换/时钟漂移导致登录失败 | 全员不可登录 | JWKS 缓存自动刷新；30s leeway；IdP 故障返回 502 并告警 |
| A-R4 | 软配额提示不显眼，用户误解 | 体验与公平性 | 响应头 + 控制台提示 + 审计；任务详情展示当日用量 |
| A-R5 | Redis 限流不可用时降级放行 | 短时提交洪峰 | 硬配额 DB 计数兜底；指标告警；认证绝不降级 |
| A-R6 | 模板 JSON Schema 过于自由 | 注入/资源滥用 | 仅允许声明式子集；服务端二次校验；用户不可覆盖 trust_level |
| A-R7 | platform-admin 跨租户语义混淆 | 误操作 | 显式 `X-Tenant-Id`；默认本租户；所有跨租户操作审计 |
| A-R8 | CSV 大范围导出内存膨胀 | API 抖动 | 流式生成；范围上限 366 天；必要时异步导出（P1） |

未决问题（记录到 `plans/QUESTIONS.md`）：

- Q-A01：会话 JWT 是否引入 refresh token（当前 8 小时一次性，控制台过期需重新 SSO）。
- Q-A02：审计 payload 是否保存任务 params 原文（当前只存摘要字段与哈希；复现依赖任务表）。
- Q-A03：`/auth/token` 一次性 code 换 Bearer 是否 P0 需要（当前控制台用 Cookie）。
- Q-A04：软配额超限的优先级扣减是否应按租户权重差异化（当前固定 10）。

---

## 附录 A：关键设计决策速查

1. **信封中间件最外层 + 异常处理器标记 `enveloped`**：业务代码零信封负担，且杜绝二次包装。
2. **幂等 = 租户内唯一 + 请求指纹**：同键同体重放 200，同键异体 409，数据库唯一索引兜底并发。
3. **审计链同步追加 + 链头行锁**：关键事件与业务同事务，保证「有业务必有审计」；只增不改由触发器与权限双保险。
4. **软配额排队、硬配额 429**：软配额只降有效优先级并留痕，不破坏潮汐批量提交体验。
5. **apiserver 只写 QUEUED + outbox 事件**：调度、K8s、租户资源全部下沉 scheduler/runner，控制面单向数据流。
6. **模板即契约**：判别式 params + JSON Schema + 版本化 + 默认值合并，5 类平台模板 + 6 个职能岗零代码模板开箱可用。