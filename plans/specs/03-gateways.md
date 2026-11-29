# 03 网关开发 Spec：模型网关、MCP 网关与平台 MCP Server

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：待实现
> 对齐文档：`00-architecture-brief.md`、`01a-domain-contract.md`（绑定契约，特别是 §12 网关协议）
> 覆盖故事：US-012 模型网关、US-013 MCP 网关、US-022 平台 MCP Server
> 负责文件边界：`platform/services/modelgateway/**`、`platform/services/mcpgateway/**`、
> `platform/tests/unit/{modelgateway,mcpgateway}/**`。本文只新增该文档，不修改代码。

---

## 0. 范围、边界与总体决策

### 0.1 三个交付物

| 交付物 | 监听 | 信任方向 | 核心职责 |
|---|---|---|---|
| model-gateway | 8004 | Agent Pod → 平台 | OpenAI 兼容代理、加权路由、故障转移、租户限流、token 计量、任务令牌校验 |
| mcp-gateway | 8005 | Agent Pod → 内部业务系统 | JSON-RPC 2.0 代理、注册表、服务端凭据注入、白名单、tool_uid 钉住、全量审计 |
| 平台 MCP Server | apiserver 8000，路径 `/mcp/tidal` | IDE/外部 Agent → 平台 | 五个任务工具，复用 apiserver 服务层，独立 scope 与限流 |

三者都不实现推理引擎、不做 OAuth 授权服务器、不执行 Agent 代码。P0 不支持 MCP
Resources/Prompts/Sampling/Tasks 扩展；平台 MCP Server 用 `next_poll_after_ms` 引导轮询，
不依赖 Beta 的 Tasks 扩展。

### 0.2 关键位置决策

平台 MCP Server 的**协议、工具 schema、adapter Protocol 与 `create_router(adapter)` 工厂**放在
`services/mcpgateway/platform_mcp/`，由 apiserver 在 `/mcp/tidal` 挂载。这样既满足架构简报
“apiserver 内挂载”，又遵守本 Spec 的文件边界；平台 MCP 与入站 mcp-gateway 可共享 JSON-RPC
编解码与错误码，但**不共享凭据、限流键、鉴权依赖与实例配置**。默认进程内运行；P1 若需物理隔离，
只需把 Router 换成独立 app 工厂，接口不变。

与 Spec 04（apiserver）的边界约定：若 apiserver 侧存在 `routers/mcp.py`，它只能作为**组装薄片**，
导入本包的 `create_router`/schemas 并注入 `TaskService`、`TidalStatusService`、认证依赖，**不得复制
五个工具的 inputSchema/outputSchema 或业务规则**；apiserver 负责挂载、RBAC/租户注入与 service 集成测试，
本包负责协议契约、参数/输出校验、限流与平台 MCP 单测。两侧测试可共存：本包是契约测试，
`tests/unit/apiserver/test_mcp.py` 是集成测试。该挂载点作为集成依赖交接给 apiserver 负责人。
对外规范路径固定为 `/mcp/tidal`；若 Spec 04 中出现 `/mcp` 简写，以本 Spec 的完整路径为准。

### 0.3 文件布局

```text
platform/services/modelgateway/
  main.py            # FastAPI 应用、路由、启动装配
  config.py          # ModelGatewaySettings（TIDAL_MGW_*）
  schemas.py         # EndpointConfig、ChatRequest 校验、OpenAI 错误体
  auth.py            # 任务 JWT 校验依赖
  routing.py         # 端点选择、加权、故障转移
  upstream.py        # httpx 客户端、SSE 原始字节透传
  circuit.py         # 端点熔断器
  ratelimit.py       # Redis 令牌桶（Lua）
  metering.py        # usage 提取/估算、UsageRepo 适配
  mock.py            # 确定性 mock 上游
  metrics.py         # Prometheus 指标
  errors.py          # OpenAI 风格错误映射

platform/services/mcpgateway/
  main.py            # 入站网关 FastAPI 应用（8005）
  config.py          # McpGatewaySettings（TIDAL_MCP_*）
  schemas.py         # JSON-RPC 信封、注册表 DTO、工具调用 DTO
  repo.py            # McpServerRepo / ToolVersionRepo / GrantRepo（PG）
  registry.py        # 注册表 CRUD 服务
  proxy.py           # JSON-RPC 转发、SSE 中继、协议版本适配
  hashing.py         # canonical_json、schema_hash、tool_uid
  pinning.py         # tools/list 发现、哈希钉住、冻结与批准
  policy.py          # 授权矩阵、allowlist、参数约束、审批令牌
  credentials.py     # CredentialBroker 协议、VaultBroker、PGEncryptedBroker
  ssrf.py            # 注册与调用时 URL/DNS 校验
  sanitize.py        # 结果包裹、截断、脱敏、注入模式标记
  audit.py           # AuditRepo 适配与审计字段组装
  ratelimit.py       # 租户/服务器令牌桶
  errors.py          # JSON-RPC 错误码
  platform_mcp/      # 平台 MCP Server（Router，由 apiserver 挂载）
    router.py        # /mcp/tidal 路由、initialize/ping/tools
    schemas.py       # 五个工具的 inputSchema/outputSchema
    adapter.py       # 复用 apiserver 服务层的抽象适配器
    auth.py          # IDE 用户令牌、scope、租户声明校验
    ratelimit.py     # 平台 MCP 独立限流（Redis 前缀不同）

platform/services/mcpgateway/migrations/versions/   # 网关相关表 Alembic 迁移
platform/tests/unit/modelgateway/**                 # 纯单测，httpx.MockTransport + fakeredis
platform/tests/unit/mcpgateway/**                   # 纯单测，含 platform_mcp
```

共享域契约只从 `platform/tidal/` 导入：`UsageRepo`、`AuditRepo`、`Task`、`TaskState`、
`TidalError` 及配置基类；网关不得在 `tidal/` 内新增 I/O 代码。所有外部输入在网关边界用
Pydantic v2 `extra="forbid"` 校验；所有更新返回新对象，不原地修改请求或响应。

---

## 1. model-gateway（US-012）

### 1.1 角色与请求流

Agent Pod 只认识 `http://model-gateway.tidal-system:8004/v1`，使用 OpenAI SDK 或
`agent-runtime` 的 `llm` 客户端，自动携带平台签发的**任务令牌**。网关完成六步：
校验令牌并派生租户 → 租户令牌桶限流 → 按模型选择端点（加权、熔断过滤）→
注入上游凭据并转发（普通响应或 SSE 透传）→ 提取 usage 并写 `UsageRepo` →
返回。任何一步失败都映射为 OpenAI 兼容错误体，客户端无需了解内部端点。

### 1.2 端点配置 schema

配置来源：`TIDAL_MGW_ENDPOINTS`（JSON 字符串）或 `TIDAL_MGW_CONFIG_FILE`（YAML/JSON）。
启动时解析为 frozen Pydantic 列表；非法配置直接启动失败（fail fast），缺失密钥的端点标记为
`disabled` 而不阻断其余端点。默认端点名使用占位名 **`deepseek-v4.1-flash-1017`**。

```python
class EndpointConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.\-]{1,63}$")
    base_url: str                    # http(s)://host[:port]/v1，禁止 userinfo/query/fragment
    api_key_env: str | None = None   # 只存环境变量名，绝不存密钥值
    models: list[str] = Field(min_length=1)
    weight: float = Field(default=1.0, gt=0)
    timeout_s: float = Field(default=120.0, gt=0, le=600)
    stream_idle_timeout_s: float = Field(default=60.0, gt=0)
    max_attempts: int = Field(default=1, ge=0, le=2)
    headers: dict[str, str] = {}     # 仅静态、非敏感头
    mock_behavior: Literal["ok", "fail_5xx", "timeout", "rate_limit", "stream_abort"] = "ok"
```

默认配置示例：

```yaml
endpoints:
  - name: deepseek-v4.1-flash-1017
    base_url: http://vllm-deepseek.tidal-inference.svc:8000/v1
    api_key_env: TIDAL_UPSTREAM_DEEPSEEK_V41_KEY
    models: [deepseek-v4.1-flash-1017]
    weight: 100
  - name: deepseek-v4.1-flash-1017-b
    base_url: http://vllm-deepseek-b.tidal-inference.svc:8000/v1
    api_key_env: TIDAL_UPSTREAM_DEEPSEEK_V41_B_KEY
    models: [deepseek-v4.1-flash-1017]
    weight: 50
model_aliases:
  default: deepseek-v4.1-flash-1017
```

约束：`name` 唯一；同一 `(endpoint, model)` 只能出现一次；`base_url` 只允许 http/https，
生产非 mock 环境要求 https 或显式 `TIDAL_MGW_ALLOW_HTTP=true`（集群内 vLLM 可开）；
密钥只在启动时读入内存，日志与 `/metrics` 不得出现；`api_key_env` 为 `None` 表示上游无需密钥
（如集群内 vLLM），声明了变量名但环境变量为空时端点 `disabled`，`/readyz` 返回 503 并列出缺失的变量名。模型解析顺序：请求 `model` 精确匹配端点名 →
匹配 `models` 列表 → `model_aliases` → 404 `model_not_found`，不静默回退到默认模型。

### 1.3 HTTP 契约

#### 1.3.1 `POST /v1/chat/completions`

请求必须是 JSON 对象，最大 1 MiB；必填 `model: str`、`messages: list`（每条含 `role`，
`content` 为字符串或内容块数组）。`extra="allow"` 以兼容 OpenAI SDK 的新字段，但以下字段
由网关接管或删除：`api_key`、`tenant`、`user`（不允许用 body 声明租户）。支持透传
`temperature/top_p/max_tokens/stop/seed/tools/tool_choice/response_format/stream/stream_options`。
`stream=true` 时进入 SSE 分支。非流式响应原样透传上游 JSON，但保证 `usage` 存在：
上游缺失时由网关按字符数估算并写入副本（不修改上游原对象）。

响应头附加：`x-tidal-request-id`、`x-tidal-endpoint`、`x-tidal-model`；
`x-tidal-usage-estimated: true|false`。错误体统一为
`{"error": {"message", "type", "code", "param"}}`，HTTP 状态：400 参数错、
401 令牌无效、403 租户不匹配/无 scope、404 模型不存在、429 限流/配额、
502 上游错误、503 全部端点不可用、504 超时。

#### 1.3.2 SSE 流式透传

这是保真度要求最高的路径，必须做到**原始字节透传**：

1. 用 `httpx.AsyncClient.stream("POST", ...)` 打开上游，设置
   `Accept: text/event-stream`，关闭自动解压以外的任何缓冲。
2. 响应头下发 `content-type: text/event-stream; charset=utf-8`、
   `cache-control: no-cache`、`x-accel-buffering: no`、`connection: keep-alive`。
3. 逐块读取 `response.aiter_raw()`，**立即** `yield` 原始 bytes；不重新序列化 JSON，
   不合并事件，不改写 `event:`/`id:`/注释/心跳，确保厂商扩展字段与 `[DONE]` 原样到达客户端。
4. 旁路解析仅用于计量：维护行缓冲，识别 `data: {...}` 中最后的 `usage` 字段与 `[DONE]`；
   解析失败不打断流，只记 `stream_parse_errors_total`。
5. 客户端断开时通过 ASGI 取消向上游传播，关闭连接并释放并发信号量；不得把半条流写回。
6. **首字节已下发后禁止重试或故障转移**。流中上游超时/断连时，发一条
   `data: {"error":{"message":"upstream stream interrupted","type":"upstream_error","code":"stream_interrupted"}}`
   然后关闭；绝不拼接第二个端点的输出。
7. 流空闲超时默认 60s（两次 chunk 之间），总时长可达 600s；超时触发上述错误事件。

若客户端未设置 `stream_options.include_usage=true`，网关不擅自注入该字段，改用估算：
`prompt_tokens=ceil(序列化 messages 的字符数/4)`，`completion_tokens=ceil(输出文本字符数/4)`，
并在日志标记 `estimated=true`。若客户端显式要求 include_usage 而上游支持，则采用上游真实 usage。

#### 1.3.3 `GET /v1/models`

返回 OpenAI 列表格式，需认证。按端点声明的 models 去重，`owned_by` 固定 `tidal`；
额外字段 `x_tidal_endpoints` 列出提供该模型的健康端点名（不暴露 base_url/密钥）。
```json
{"object": "list", "data": [
  {"id": "deepseek-v4.1-flash-1017", "object": "model",
   "created": 1763740800, "owned_by": "tidal"}
]}
```

#### 1.3.4 健康与指标

`GET /healthz` 永远 200（进程存活）；`GET /readyz` 在无可用端点（全部 disabled 且非 mock）
时 503；`GET /metrics` 暴露 Prometheus 指标。指标至少包含：按端点/模型的请求数、错误数、
延迟直方图、首 token 延迟、流中断数、限流拒绝数、token 计数、熔断状态、上游重试次数。
### 1.4 加权路由、故障转移、重试与熔断

每次请求的端点候选集 = 支持该模型 ∧ 端点已启用 ∧ 熔断器非 OPEN ∧ 密钥存在。候选按
`weight` 做加权随机：`r = rng.uniform(0, sum(weights))`，依次累减选中；随机源可注入，
测试用固定种子。权重只影响首选，不改变故障转移顺序。路由逻辑必须是纯函数
`pick_endpoint(model, candidates, rng) -> EndpointConfig`，便于 100% 单测。

重试规则（默认总尝试次数 `TIDAL_MGW_MAX_ATTEMPTS=2`，即 1 次重试）：

| 情形 | 是否重试 | 说明 |
|---|---|---|
| 连接失败 / DNS / 连接超时 | 是，换端点 | 请求尚未到达上游，安全 |
| 上游 408 / 429 / 500 / 502 / 503 / 504 | 是，换端点或同端点 | 退避 `100ms * 2^n` 加 ±20% 抖动，429 最多等 1s |
| 上游 400 / 401 / 403 / 404 / 422 | 否 | 参数/鉴权错误，重试无意义；401/403 额外标记该端点鉴权异常 |
| 首个 SSE 字节已下发 | 否 | 只能中断并报错，禁止混合两个端点的流 |
| 客户端已断开 | 否 | 立即取消上游 |

故障转移顺序：首选端点失败后，在剩余健康候选中再次加权选择；同一端点若 `max_attempts=0`
则不再尝试。重试期间总超时为 `timeout_s`，不得因退避无限延长。非流式请求只有在
**未收到任何响应体**时才可重试；收到响应体后失败按原样报错。

熔断器为每端点每进程状态机：`CLOSED → OPEN → HALF_OPEN → CLOSED/OPEN`。CLOSED 下滚动窗口
20 次请求，连续失败 5 次或失败率 ≥50%（且样本 ≥10）转 OPEN，持续
`TIDAL_MGW_BREAKER_OPEN_S=30`；到期进入 HALF_OPEN，只放行 1 个探测请求，成功则 CLOSED，
失败则重新 OPEN 并把冷却时间翻倍（上限 300s）。429 计入失败但权重减半；4xx 参数错误不计入。
多副本下熔断状态不共享，允许短暂不一致，依靠指标与上游健康检查兜底；P1 可把计数放 Redis。

超时层次：连接 5s；非流式总超时 120s（可配，上限 600s）；流式空闲 60s；上游读取单块大小
上限 1 MiB。超时映射 504 `upstream_timeout`，连接拒绝映射 502 `upstream_unavailable`。
全部候选不可用映射 503 `no_healthy_endpoint` 并带 `Retry-After`。

### 1.5 租户令牌桶限流（Redis）

限流维度为**租户**（claim `tidal:tenant`），使用 Redis Hash + Lua 原子脚本实现令牌桶。
桶参数：`capacity=burst`（默认 10），`rate=rps`（默认 5），每次 chat 请求 cost=1。
键 `mgw:rl:{tenant_id}`，TTL 自动清理空闲桶。脚本用 Redis `TIME` 取时间，避免多副本时钟漂移：

```lua
-- KEYS[1]=bucket key; ARGV: capacity, rate_per_s, cost, ttl_ms
local now = redis.call('TIME')
local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
local cap = tonumber(ARGV[1]); local rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3]); local ttl = tonumber(ARGV[4])
local v = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(v[1]); local ts = tonumber(v[2])
if tokens == nil or ts == nil then tokens = cap; ts = now_ms end
local elapsed = math.max(0, now_ms - ts)
tokens = math.min(cap, tokens + elapsed * rate / 1000)
if tokens >= cost then
  tokens = tokens - cost
  redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now_ms)
  redis.call('PEXPIRE', KEYS[1], ttl)
  return {1, math.floor(tokens), 0}
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now_ms)
redis.call('PEXPIRE', KEYS[1], ttl)
return {0, math.floor(tokens), math.ceil((cost - tokens) / rate * 1000)}
```

返回值 `{allowed, remaining, retry_after_ms}`。拒绝时 HTTP 429，`Retry-After` 为
`ceil(retry_after_ms/1000)`，错误码 `rate_limit_exceeded`，响应头带
`X-RateLimit-Limit`、`X-RateLimit-Remaining`。Lua 保证“读-算-写”原子，多副本并发下不会超发。
`rate_limit_fail_open=true`（默认）时 Redis 不可用则放行并 `mgw_ratelimit_degraded_total+1`；
设为 false 时返回 503，需在可用性与保护之间显式选择。

第二道闸是 token 预算：若令牌含 `tidal:token_budget`（正整数），使用
`mgw:budget:{task_id}` 计数，调用前读、调用后 `INCRBY` 实际 total_tokens；超预算时
429 `token_budget_exceeded`。该预算为软上限（并发请求可能小幅超发），用于阻止 Agent 死循环烧穿任务预算。
第三道闸是租户日 token 配额：读 Redis 缓存 `mgw:quota:{tenant}:{YYYYMMDD}`（TTL 60s），
未命中回退 `UsageRepo.daily_totals`，达到 `TenantQuota.daily_tokens` 时 429 `quota_exceeded`，
响应体带 `retry_after`（次日 00:00 Asia/Shanghai）。

### 1.6 逐请求 token 计量 → UsageRepo

每次成功或失败但已产生 usage 的调用都写一条计量。提取优先级：
上游响应 `usage.prompt_tokens/completion_tokens/total_tokens`（含 `prompt_tokens_details.cached_tokens`）
→ 流式最后一条 usage 事件 → 估算值。构造契约中的 `UsageRecord`：
`tenant_id` 来自令牌，`task_id` 来自 `tidal:task`（缺失用 `"untracked"`），`ts=UTC now`，
`tokens=total_tokens`，`cpu_seconds=0.0`。调用 `UsageRepo.record` 为异步、失败重试 3 次；
仍失败则写入进程内有界队列（上限 10,000 条）并由后台任务重试，同时告警；**计量失败不得
导致用户请求失败**。结构化日志记录 `request_id/tenant/task/model/endpoint/prompt/completion/
cached/estimated/latency_ms/stream`，默认不记录 prompt 原文（`TIDAL_MGW_LOG_PROMPTS=false`），
避免审计库与日志成为敏感数据泄露点。指标 `mgw_tokens_total{tenant,model,kind}`。

### 1.7 mock 模式（无真实上游）

`TIDAL_MGW_MOCK=1` 或端点 `base_url` 以 `mock://` 开头时启用。Mock 上游不发起任何网络请求，
响应由请求内容确定性生成：

- 摘要 `d = sha256(canonical_json(messages + tools + model))`；文本内容固定为
  `"[mock:{d[:12]}] deterministic response"`，相同请求永远相同输出。
- 非流式：`id="chatcmpl-mock-"+d[:16]`，`usage` 用与真实估算相同的字符/4 规则，
  `finish_reason="stop"`。
- 流式：把文本按固定 8 字符切片，逐片输出 `chat.completion.chunk`，最后输出带 usage 的
  终块与 `[DONE]`；每块之间可选 `TIDAL_MGW_MOCK_LATENCY_MS`（默认 0，测试可设）。
- 故障注入：端点 `mock_behavior=fail_5xx|timeout|rate_limit|stream_abort` 在 mock 模式下生效，
  用于验证故障转移、熔断与流中断，不污染真实端点配置。
- Mock 模式不读取 api key，`/readyz` 始终就绪；`/v1/models` 与真实模式一致。

### 1.8 认证：任务令牌校验

`Authorization: Bearer <JWT>`，使用 PyJWT 校验：
签名（开发态 HS256 + `TIDAL_DEV_AUTH_SECRET`；生产态 OIDC JWKS，缓存 300s）、
`exp`（允许 30s 时钟偏差）、`aud` 包含 `TIDAL_MGW_JWT_AUD=model-gateway`。
必填 claims：`sub`（用户 uid）、`tidal:tenant`。可选：`tidal:task`、`tidal:role`、
`tidal:scopes`、`tidal:token_budget`。scope 规则：声明了 `tidal:scopes` 时必须含 `model:chat`；
未声明时按角色映射（employee/tenant-admin 默认含 `model:chat`，auditor 不含），
以兼容契约 §9 中不含 scopes 的开发态任务令牌。
若请求头有 `X-Tidal-Tenant`，必须与 claim 完全一致，否则 403 `tenant_mismatch`；
**绝不能**只信请求头或 body。令牌中的 `tidal:task` 只用于计量与预算，不能凭它替代租户。
校验逻辑是纯函数 `principal_from_token(token, key_provider) -> Principal`，便于伪造/过期/
错 audience/缺 scope 等参数化测试。401 响应带 `WWW-Authenticate: Bearer error="invalid_token"`。
---

## 2. mcp-gateway（US-013）

### 2.1 协议：JSON-RPC 2.0 over Streamable HTTP

对 Agent 暴露 `POST /mcp/{server_name}`，Content-Type `application/json`。请求必须为**单个**
JSON-RPC 2.0 对象；数组批量请求返回 `-32600`（MCP 当前不支持 batch）。下游响应：
上游返回 JSON 则原样返回 JSON；上游返回 `text/event-stream` 则逐事件中继 SSE（用于服务端
通知/进度）。`Accept` 必须包含 `application/json` 或 `text/event-stream`，否则 406。
通知（无 `id`）执行后返回 202 空体；请求错误按 JSON-RPC 规范返回 HTTP 200 + `error`，
只有鉴权失败返回 401、SSRF 注册失败返回 400。

请求头：`Mcp-Method`、`Mcp-Name` 若存在必须与 body 的 `method`、`params.name` 一致，
不一致返回 `-32600`；当 `MCP-Protocol-Version: 2026-07-28` 时这两个头**必填**（缺失即
`-32600`），旧版客户端可省略。这两个头用于 L7 限流与审计，不替代 body 校验。网关本地处理：
`ping`（返回 `{}`）、`initialize`（协商协议版本，支持 `2026-07-28` 与 `2025-06-18`，
能力声明 `{"tools":{"listChanged":false}}`）、`notifications/initialized`（202）。
`tools/list`、`tools/call` 代理到上游；`resources/*`、`prompts/*`、`sampling/*` P0 返回 `-32601`。
`2026-07-28` 无状态模式不保存会话；旧版上游若返回 `Mcp-Session-Id`，在
`TIDAL_MCP_LEGACY_SESSION=true` 时把 `(tenant, server, client_session)` 映射存 Redis，
TTL 30 分钟，仅用于兼容存量 Server，新接入一律无状态。

认证：Bearer 任务 JWT，`aud` 含 `mcp-gateway`，`tidal:tenant` 必填；scope 规则与模型网关一致：
声明 `tidal:scopes` 时必须含 `mcp:call`，未声明时 employee/tenant-admin 角色默认允许。
租户只能来自令牌；`X-Tidal-Tenant` 若存在必须一致。网关在调用上游前**删除**入站
`Authorization`、`Cookie`、`X-Tidal-*`，只使用自己构造的上游凭据头。

### 2.2 注册表 CRUD 与 `mcp_servers` DDL

管理 API（platform-admin 专属，挂 apiserver 管理面或被其代理，统一响应信封）：
`GET /api/v1/mcp/servers?page=&limit=&enabled=`；`POST /api/v1/mcp/servers`；
`GET/PATCH /api/v1/mcp/servers/{name}`（PATCH 带 `If-Match: <version>` 乐观锁）；
`DELETE` 仅软删除（`enabled=false`），有授权记录时拒绝硬删；
`POST /{name}/discover` 触发 `tools/list`；`GET /{name}/tools?state=`；
`POST /{name}/tools/{tool_name}/approve`（body 含 `tool_uid`）；`POST /{name}/tools/{tool_name}/revoke`。
`auth_ref` 只写不读，任何响应都返回 `auth_ref_set: bool` 而非路径或密钥。

```sql
CREATE TABLE mcp_servers (
  name              text PRIMARY KEY
                    CHECK (name ~ '^[a-z][a-z0-9-]{1,62}$'),
  base_url          text NOT NULL,
  transport         text NOT NULL DEFAULT 'streamable_http'
                    CHECK (transport = 'streamable_http'),
  auth_type         text NOT NULL DEFAULT 'none'
                    CHECK (auth_type IN ('none','api_key','bearer',
                                         'oauth2_client_credentials','oauth2_token_exchange')),
  auth_ref          text,                  -- Vault 路径或 pg://credential-id，不落明文
  tool_allowlist    jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {tool: "L0".."L3"}
  param_constraints jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {tool:[{path,op,value|values}]}
  tool_hashes       jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {tool: tool_uid} 已批准快照
  visible_tenants   text[] NOT NULL DEFAULT '{}'::text[],  -- 空=不对任何租户可见
  enabled           boolean NOT NULL DEFAULT false,
  timeout_s         integer NOT NULL DEFAULT 30 CHECK (timeout_s BETWEEN 1 AND 120),
  max_result_bytes  integer NOT NULL DEFAULT 1048576
                    CHECK (max_result_bytes BETWEEN 1024 AND 16777216),
  version           integer NOT NULL DEFAULT 1,
  created_by        text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE mcp_tool_versions (
  server_name   text NOT NULL REFERENCES mcp_servers(name) ON DELETE CASCADE,
  tool_name     text NOT NULL,
  tool_uid      text NOT NULL,              -- sha256 hex，见 §2.5
  schema_hash   text NOT NULL,
  schema_doc    jsonb NOT NULL,
  state         text NOT NULL
                CHECK (state IN ('PENDING','ACTIVE','REVOKED','BLOCKED')),
  approved_by   text,
  approved_at   timestamptz,
  discovered_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (server_name, tool_name, tool_uid)
);
CREATE UNIQUE INDEX uq_mcp_one_active_tool
  ON mcp_tool_versions (server_name, tool_name) WHERE state = 'ACTIVE';
CREATE INDEX idx_mcp_tool_versions_state
  ON mcp_tool_versions (server_name, state);

CREATE TABLE tenant_mcp_grants (
  tenant_id     text NOT NULL,
  server_name   text NOT NULL REFERENCES mcp_servers(name) ON DELETE CASCADE,
  enabled       boolean NOT NULL DEFAULT true,
  tool_levels   jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 只能降级，不能超过 server allowlist
  created_by    text NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, server_name)
);

CREATE TABLE mcp_credentials (               -- 仅开发态 PGEncryptedBroker；生产用 Vault
  tenant_id     text NOT NULL,
  server_name   text NOT NULL REFERENCES mcp_servers(name) ON DELETE CASCADE,
  ciphertext    bytea NOT NULL,
  nonce         bytea NOT NULL,
  key_version   integer NOT NULL DEFAULT 1,
  updated_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, server_name)
);
```

`base_url` 写入前必须通过 §2.8 的 SSRF 校验；`visible_tenants` 为空视为不可见（默认拒绝）。
对 `PATCH` 的每次变更递增 `version`，并审计字段级 diff（敏感字段只记录“已变更”）。

### 2.3 凭据服务端注入（沙箱零凭据）

Agent Pod 内只有短期任务 JWT，**永远没有** Git/Jira/数据库凭据。`CredentialBroker` 协议：

```python
class UpstreamCredential(BaseModel):
    model_config = ConfigDict(frozen=True)
    headers: dict[str, str]
    expires_at: datetime
    lease_id: str

class CredentialBroker(Protocol):
    async def fetch(self, tenant_id: str, server_name: str,
                    auth_type: str, auth_ref: str) -> UpstreamCredential: ...
```

实现一：`VaultBroker`（生产）。KV v2 路径
`secret/data/tenants/{tenant_id}/mcp/{server_name}`，Pod 身份换成 Vault token 的动作由网关
自己完成（K8s auth / SPIFFE），租户业务凭据按租户路径隔离；响应包装（response wrapping）
一次性领取；lease TTL 默认 600s、上限 900s。实现二：`PGEncryptedBroker`（开发/测试）。
AES-256-GCM，`nonce` 每条 12 字节随机，AAD=`tenant_id + "|" + server_name`，密钥来自
`TIDAL_MCP_CRED_KEY`（base64 32 字节），`key_version` 支持轮换。两者对外行为一致，业务代码
只依赖协议，禁止把 `SELECT secret` 写进工具逻辑。

注入时构造唯一的上游头：`api_key` → `X-API-Key`；`bearer` → `Authorization: Bearer`；
OAuth2 client credentials → 向配置的 token endpoint 换取短时 token 并缓存至过期前 60s。
**入站 Authorization 一律不转发**，入站 Cookie 一律不转发；出站请求头白名单
`Authorization/X-API-Key/Accept/Content-Type/Mcp-Method/Mcp-Name/User-Agent/traceparent`。
凭据只存在于网关内存，日志、审计、异常栈、`/metrics` 均不得出现；structlog 处理器
对键名匹配 `authorization|api[_-]?key|token|secret|cookie` 一律替换为 `***`。
缓存 key 必须含 `tenant_id`，跨租户读取在缓存层就被阻断；刷新用 Redis `SET NX PX 5000`
单飞锁，避免惊群。Broker 不可用返回 `-32005 CREDENTIAL_UNAVAILABLE`，**不得**回退到过期
超过 `expires_at` 的缓存；租约未过期时可继续使用缓存，这是唯一降级。

### 2.4 租户→server 授权矩阵与 tool_allowlist

一次 `tools/call` 的判定顺序（任一失败即拒绝，默认拒绝）：

1. 服务器存在且 `enabled=true`；
2. 目标 URL 通过 §2.8 运行时 SSRF 复核；
3. `tenant_mcp_grants(tenant, server).enabled=true`，且 tenant 在 `visible_tenants` 中
   （`visible_tenants` 含特殊值 `*` 表示对全部租户开放；空数组表示不对任何租户开放）；
4. 工具在 `tool_allowlist` 中且级别非 L0；
5. 工具存在 ACTIVE 的 `tool_uid` 且与当前上游定义一致（§2.5）；
6. 参数约束全部通过（§2.4.2）；
7. L2/L3 审批满足；
8. 租户/服务器令牌桶有余量。

级别语义沿用调研：L1 只读自动放行；L2 写入需二次确认（approval token）；
L3 特权默认关闭，需平台管理员双人审批 + 时间窗；L0 永久禁止。`tenant_mcp_grants.tool_levels`
只能**降级**（L1<L2<L3），不能把 L0 提升，也不能超过服务器 allowlist；有效级别取两者较小值。
授权矩阵示例：

| 租户 | github | jira | postgres-ro | 说明 |
|---|---|---|---|---|
| t-alice | L1 | L1 | 无授权 | 只读代码与工单 |
| t-bob | L1 | L2 | L1 | 可建 Jira 评论（需确认），只读 SQL |
| t-team-data | 无授权 | 无授权 | L1 | 仅数据查询 |

`tools/list` 只返回当前租户被授权且状态 ACTIVE 的工具；描述与 schema 原样返回（只能来自已批准
快照），不做按租户改写，避免模型看到与批准内容不一致的定义；未授权工具完全不出现，
避免工具遮蔽与信息泄露。

#### 2.4.1 参数级约束

仅允许工具不够，还要限制参数。P0 支持以下纯函数校验器，配置在 `param_constraints`：

```json
{
  "github.create_pull_request": [
    {"path": "/owner", "op": "prefix", "value": "tidal/"},
    {"path": "/base", "op": "enum", "values": ["main", "develop"]},
    {"path": "/diff", "op": "max_len", "value": 200000}
  ],
  "postgres.query_readonly": [
    {"path": "/sql", "op": "readonly_sql"}
  ]
}
```

支持 `prefix/enum/max_len/regex/max_items/readonly_sql`。`readonly_sql` 拒绝
`INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|COPY` 等关键字（词边界、大小写不敏感），
并要求存在 `LIMIT`；数据库类 Server 还必须连接只读副本并设置 `statement_timeout`。
`path` 使用 RFC 6901 JSON Pointer；缺失字段视为违规。所有约束对归一化后的参数求值，
`args_hash` 也基于同一份归一化参数计算，保证审批与实际调用一致。

#### 2.4.2 L2/L3 审批令牌

L2 调用必须带 `X-Tidal-Approval-Token`：平台签发的 JWT，claims 含
`sub`、`tool_uid`、`args_hash`、`level=2`、`exp`（≤300s）、`aud=mcp-gateway`。
网关校验签名、`tool_uid` 与 `args_hash` 完全匹配；参数一旦变化审批即失效。L3 需
`level=3` 且 `approvers` 至少两个不同 uid，或携带管理员时间窗记录；P0
`TIDAL_MCP_ENABLE_L3=false` 时直接拒绝。审批令牌不进入沙箱，由控制台/IDE 在用户确认后换取。

### 2.5 tool_uid 哈希钉住（防 rug pull）

工具身份固定为 `tool_uid`，由规范化 schema 计算：

```python
def canonical_json(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")

def schema_hash(tool: dict) -> str:
    doc = {k: tool.get(k) for k in
           ("name", "description", "inputSchema", "outputSchema", "annotations")
           if tool.get(k) is not None}
    return hashlib.sha256(canonical_json(doc)).hexdigest()

def tool_uid(server: str, tool_name: str, s_hash: str) -> str:
    return hashlib.sha256(
        f"{server}\x00{tool_name}\x00{s_hash}".encode()).hexdigest()
```

`description` 与 `annotations` 参与哈希，因为提示注入常藏在描述里；description 上限
8192 字节，工具名必须匹配 `^[A-Za-z0-9_.-]{1,128}$`，重复/遮蔽（同名不同 Server 聚合时）
直接拒绝加载。发现与钉住流程：

1. `POST /{name}/discover`（管理员）或租户 `tools/list` 时，网关调用上游 `tools/list`；
2. 对每个工具计算 `schema_hash`/`tool_uid`，写入 `mcp_tool_versions`，新记录状态 `PENDING`；
3. 平台管理员审批后状态 `ACTIVE`，同时更新 `mcp_servers.tool_hashes` 快照；
4. **首次发现默认不自动批准**（`TIDAL_MCP_AUTO_APPROVE_DISCOVERY=false`），未批准工具对租户不可见、
   调用返回 `-32003 TOOL_NOT_APPROVED`；
5. 上游 schema 变化产生新 `tool_uid`：新记录 `PENDING`，旧 ACTIVE 保留但**冻结**；
   一旦在 `tools/list` 或调用前复核中发现上游定义与 ACTIVE 不一致，立即停止调用并返回
   `-32004 TOOL_SCHEMA_CHANGED`，旧工具从租户可见列表移除；
6. 管理员批准新哈希后，新记录 ACTIVE，旧记录 REVOKED，`tool_hashes` 更新；批准动作入审计。

调用前复核：若该 Server 最近一次成功发现超过 `TIDAL_MCP_REDISCOVER_S=300`，在真正
`tools/call` 前先做一次 `tools/list`（带 5s 超时；失败则 fail closed，返回
`-32006 UPSTREAM_UNAVAILABLE`）。发现结果按 `(tenant, server)` 缓存 60s，减少上游压力。
`user_arguments` 不能覆盖工具名或 `tool_uid`；`tools/call` 的 `params.name` 必须映射到
ACTIVE 工具。管理员批准接口必须校验 `tool_uid` 与最新发现一致，防止批准过期快照。

### 2.6 全量调用审计（AuditRepo）

每次 `tools/call`（允许、拒绝、限流、上游错误）以及每次 `tools/list` 发现/冻结都追加审计，
调用契约中的 `AuditRepo.append`（哈希链由该实现负责）。网关组装的审计载荷至少包含：

```text
trace_id, tenant_id, user_id(sub), task_id, server_name, tool_name, tool_uid,
args_hash, decision(allowed|denied|error), deny_reason, policy_version,
upstream_status, latency_ms, result_bytes, redactions, truncated, estimated
```

`args_hash = sha256(canonical_json(normalized_arguments))`；**不存原始参数与结果**，
只存哈希与脱敏摘要（必要时在受控 Loki 中用 `trace_id` 取样本）。`policy_version` 取
`mcp_servers.version` 与工具 ACTIVE 记录的组合。审计写入在返回结果前同步完成；
默认 `TIDAL_MCP_AUDIT_FAIL_MODE=closed`：审计不可用则拒绝所有工具调用，宁可不可用也不可
不可审计；可配置 `open` 仅对 L1 放行并写本地有界缓冲。`tools/list` 审计失败只降级告警。
限流拒绝同样全量审计，不因高频拒绝而采样；审计写入速率异常由独立告警处理。

### 2.7 结果消毒与 prompt injection 缓解

工具描述、工具结果、模型输出三者都不可信。网关负责结果侧，Agent 侧提示词负责语义边界，
两者必须同时存在：

1. **包裹**：对 `content` 中的 `text` 块，改写为
   `<untrusted_tool_result server="..." tool="..." tool_uid="...">...</untrusted_tool_result>`，
   并在 `_meta.tidal.untrusted=true` 标记；结构化 `structuredContent` 不改键，逐个字符串
   扫描并在 `_meta.tidal.redactions` 报告。客户端可识别这是一个不可信边界。
2. **截断**：按 `max_result_bytes` 限制总字节（默认 1 MiB，单工具可覆写），超限截断并在
   `_meta.tidal.truncated=true`；对文本再限制 `max_result_chars`（默认 200,000），防止打爆上下文。
3. **脱敏**：正则扫描 AWS `AKIA[0-9A-Z]{16}`、GitHub `ghp_/gho_/ghs_`、OpenAI/Anthropic
   风格 `sk-...`、PEM 私钥头、JWT `eyJ...`，命中替换为 `[REDACTED:<type>]` 并计数；
   永不回传扫描命中的原文到审计。
4. **净化**：移除除 `\n\r\t` 外的 C0 控制字符、零宽字符（U+200B/U+200C/U+200D/U+FEFF）
   与双向控制符（U+202A–U+202E），降低隐藏指令与显示欺骗。
5. **标记不执行**：结果中若出现 `ignore previous instructions`、`system:`、
   `you must call` 等模式，只增加 `suspicious_patterns` 计数并告警，**不**自动触发任何写入工具；
   读取结果永远不能直接驱动 L2/L3 写入，必须经过策略引擎与人工/elicitation 确认。
6. **描述静态扫描**：注册与发现时扫描工具描述/schema 中的外链 URL、可疑指令短语、超长描述；
   URL 主机不在 allowlist 时标红并要求管理员显式批准，未批准的工具不得 ACTIVE。
7. **上游返回重定向**一律不跟随；上游返回 HTML/超大二进制按不透明数据截断，不做 HTML 渲染。

### 2.8 SSRF 防护

注册时与每次调用前都执行同一套校验，结果缓存 60s（负面也缓存）：

- URL 只允许 `https`；开发态 `TIDAL_MCP_ALLOW_HTTP=true` 才允许 http；
  禁止 userinfo、fragment；端口默认 443，其他端口必须在允许列表。
- 解析所有 A/AAAA 记录；每个 IP 都必须属于“公网可路由”或**管理员内网白名单**
  `TIDAL_MCP_INTERNAL_CIDR_ALLOWLIST`。默认拒绝：私有地址、回环、链路本地
  （含 `169.254.169.254` 云元数据）、保留、多播、未指定、IPv6 ULA/链路本地。
- 主机名黑名单：`localhost`、以 `.local`/`.internal` 结尾的域名，除非命中
  `TIDAL_MCP_HOST_ALLOWLIST`（精确主机或点边界后缀，如 `.svc.cluster.local`）。
  `TIDAL_MCP_REQUIRE_ALLOWLIST=true`（生产默认）时，任何主机都必须命中主机 allowlist。
- `httpx` 设置 `follow_redirects=False`，3xx 直接视为 SSRF 失败；禁止 CONNECT/代理环境变量
  （`trust_env=False`）。
- DNS rebinding 残余风险：解析后立即连接、短缓存、并依赖 mcp-gateway 的 egress
  NetworkPolicy 只放行 allowlist 目的地；P1 可改为解析 IP 直连 + Host/SNI 绑定。
- 上游响应大小按 `max_result_bytes` 边读边计数，超限中断并返回 `-32007 RESULT_TOO_LARGE`；
  连接 5s、读取 30s、工具调用总 60s。
- 工具参数中的 URL 不用于发起请求；凭据只发往注册的 `base_url`，绝不发往结果或参数中的地址。

### 2.9 速率限制与背压

两级令牌桶，Lua 算法与 §1.5 相同：租户+服务器 `mcp:rl:{tenant}:{server}`（默认 20 rps，
burst 40），服务器全局 `mcp:rl:server:{server}`（默认 100 rps，burst 200）；`tools/list`
单独 `mcp:disc:{tenant}:{server}`（5 rps）防止发现风暴。L2/L3 另加并发信号量（默认 4/2）。
超限返回 JSON-RPC `error.code=-32002`，`data={"retry_after_ms":...,"code":"RATE_LIMITED"}`，
HTTP 仍为 200；同时写审计。Redis 不可用时 `TIDAL_MCP_RATELIMIT_FAIL_OPEN=true` 放行并告警，
避免网关成为单点；生产可改为 fail-closed。对同一租户连续拒绝触发指标
`mcp_ratelimit_denied_total{tenant,server}`，超过阈值告警。

### 2.10 JSON-RPC 错误码

| code | 含义 | 典型场景 |
|---|---|---|
| -32700 | Parse error | 非法 JSON |
| -32600 | Invalid request | 信封错、批量请求、头体不一致 |
| -32601 | Method not found | resources/prompts 等未支持方法 |
| -32602 | Invalid params | 参数 schema 校验失败 |
| -32603 | Internal error | 未预期异常（不泄露堆栈） |
| -32001 | Forbidden | 租户无授权、工具未在白名单、参数违规 |
| -32002 | Rate limited | 令牌桶拒绝，带 retry_after_ms |
| -32003 | Tool not approved | 工具 PENDING/未批准 |
| -32004 | Tool schema changed | 哈希不匹配，已冻结 |
| -32005 | Credential unavailable | Vault/加密库不可用 |
| -32006 | Upstream unavailable | 上游超时/5xx/发现失败 |
| -32007 | Result too large | 超过 max_result_bytes |
| -32008 | Blocked destination | SSRF 校验失败 |

不得把上游错误体、凭据、内部地址原样返回给 Agent；上游状态码与摘要写审计，客户端只看到
稳定的平台错误码与可重试提示。

---

## 3. 平台 MCP Server（US-022）

### 3.1 挂载、认证与协议

apiserver 在启动时 `include_router(platform_mcp.router, prefix="/mcp/tidal")`。该 Router 使用
**独立**的鉴权依赖、Redis 限流前缀与审计 scope，不复用入站网关的凭据或连接池。
`POST /mcp/tidal` 接受 JSON-RPC 2.0 单个请求；`GET` 返回 405（不做服务端推送），
通知返回 202。`initialize` 本地处理，协商 `2026-07-28`/`2025-06-18`，能力
`{"tools":{"listChanged":false}}`；`ping` 本地返回 `{}`；`tools/list` 返回固定五个工具；
`tools/call` 分发。**不做长轮询、不做流式日志**，单次调用 2 秒硬超时
（`asyncio.timeout(2.0)`），超时返回可重试错误，避免 IDE 客户端卡死。

认证为员工 OIDC JWT（开发态 HMAC），`aud` 必须包含 `TIDAL_MCP_PLATFORM_AUD`
（默认 `https://mcp.tidal.example.com`），`sub`/`tidal:tenant` 必填；scope：
`tidal.tasks:read` 允许 list/get/queue_status，`tidal.tasks:write` 允许 submit/cancel。
`tidal.admin` **不通过 MCP 暴露**。开发态未声明 `tidal:scopes` 时按角色映射：employee/tenant-admin
获得 read+write，auditor 仅 read；显式 scopes 优先。租户由 claim 推导，工具参数不允许指定他人的 tenant；
任何 `task_id` 读取都必须校验 `task.tenant_id == claim.tenant` 且 `owner_uid == sub`
（平台管理员场景不在 MCP 开放）。

### 3.2 五个工具的 schema

所有工具 `inputSchema` 均 `additionalProperties=false`，语义校验在调用服务层前完成。
输出同时提供 `structuredContent`（下列 JSON）与 `content[{type:"text",text:<JSON>}]` 兼容旧客户端。

#### 3.2.1 `tidal_submit_task`

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["task_type", "title", "params", "idempotency_key"],
  "properties": {
    "task_type": {"enum": ["code_dev", "code_eval", "review", "doc", "data"]},
    "title": {"type": "string", "minLength": 1, "maxLength": 200},
    "params": {"type": "object"},
    "idempotency_key": {"type": "string", "minLength": 8, "maxLength": 128},
    "priority": {"type": "integer", "minimum": 0, "maximum": 100, "default": 50},
    "deadline": {"type": "string", "format": "date-time"},
    "est_cpu": {"type": "number", "minimum": 0.1, "maximum": 16},
    "est_mem_gb": {"type": "number", "minimum": 0.5, "maximum": 64},
    "est_duration_s": {"type": "integer", "minimum": 60, "maximum": 86400}
  }
}
```

outputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["task_id", "state", "idempotent_replay", "queue_position", "next_poll_after_ms"],
  "properties": {
    "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
    "state": {"enum": ["QUEUED"]},
    "idempotent_replay": {"type": "boolean"},
    "queue_position": {"type": "integer", "minimum": 1},
    "estimated_start_at": {"type": ["string", "null"], "format": "date-time"},
    "window_open": {"type": "boolean"},
    "eta_p50": {"type": ["string", "null"], "format": "date-time"},
    "eta_p90": {"type": ["string", "null"], "format": "date-time"},
    "next_poll_after_ms": {"type": "integer", "minimum": 1000}
  }
}
```

实例：`{"task_id":"...","state":"QUEUED","idempotent_replay":false,"queue_position":12,
"estimated_start_at":"2026-11-22T12:00:00Z","window_open":false,
"eta_p50":"2026-11-22T12:05:00Z","eta_p90":"2026-11-22T13:10:00Z","next_poll_after_ms":30000}`。

`params` 由对应 `task_type` 的 Pydantic schema 二次校验；`idempotency_key` 必填
（比 REST 更严），重复提交返回同一 `task_id` 且 `idempotent_replay=true`。

#### 3.2.2 `tidal_list_tasks`

inputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "properties": {
    "state": {"enum": ["DRAFT", "QUEUED", "ADMITTED", "RUNNING", "CHECKPOINTED",
                        "PREEMPTED", "SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"]},
    "task_type": {"enum": ["code_dev", "code_eval", "review", "doc", "data"]},
    "created_after": {"type": "string", "format": "date-time"},
    "page": {"type": "integer", "minimum": 1, "default": 1},
    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20}
  }
}
```

outputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["items", "total", "page", "limit", "next_poll_after_ms"],
  "properties": {
    "items": {"type": "array", "items": {
      "type": "object", "additionalProperties": false,
      "required": ["id", "title", "task_type", "state", "created_at"],
      "properties": {
        "id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
        "title": {"type": "string"}, "task_type": {"type": "string"},
        "state": {"type": "string"}, "priority": {"type": "integer"},
        "deadline": {"type": ["string", "null"], "format": "date-time"},
        "queue_position": {"type": ["integer", "null"], "minimum": 1},
        "created_at": {"type": "string", "format": "date-time"},
        "queued_at": {"type": ["string", "null"], "format": "date-time"},
        "started_at": {"type": ["string", "null"], "format": "date-time"},
        "finished_at": {"type": ["string", "null"], "format": "date-time"}
      }}},
    "total": {"type": "integer", "minimum": 0},
    "page": {"type": "integer", "minimum": 1},
    "limit": {"type": "integer", "minimum": 1},
    "next_poll_after_ms": {"type": ["integer", "null"]}
  }
}
```

强制分页，按 `created_at desc` 排序；只返回本租户本人任务（团队租户按 tenant 过滤）。

#### 3.2.3 `tidal_get_task`

inputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["task_id"],
  "properties": {"task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}}
}
```

outputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["id", "title", "task_type", "state", "next_poll_after_ms"],
  "properties": {
    "id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
    "title": {"type": "string"}, "task_type": {"type": "string"}, "state": {"type": "string"},
    "priority": {"type": "integer"},
    "deadline": {"type": ["string", "null"], "format": "date-time"},
    "attempts": {"type": "integer"}, "max_attempts": {"type": "integer"},
    "checkpoint_uri": {"type": ["string", "null"]},
    "checkpoint_step": {"type": "integer"},
    "result_uri": {"type": ["string", "null"], "description": "15 分钟签名 URL"},
    "error": {"type": ["string", "null"]},
    "tokens_used": {"type": "integer"}, "cpu_seconds": {"type": "number"},
    "created_at": {"type": "string", "format": "date-time"},
    "queued_at": {"type": ["string", "null"], "format": "date-time"},
    "started_at": {"type": ["string", "null"], "format": "date-time"},
    "finished_at": {"type": ["string", "null"], "format": "date-time"},
    "progress": {"type": "object", "additionalProperties": false,
      "properties": {"step": {"type": "integer"}, "total": {"type": "integer"}}},
    "next_poll_after_ms": {"type": ["integer", "null"]}
  }
}
```

`next_poll_after_ms`：RUNNING 2000，QUEUED 30000，终态 null。越权或不存在统一返回
`TASK_NOT_FOUND`，防止枚举；不返回日志正文。

#### 3.2.4 `tidal_cancel_task`

inputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["task_id", "reason"],
  "properties": {
    "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
    "reason": {"type": "string", "minLength": 1, "maxLength": 500}
  }
}
```

outputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["task_id", "state", "cancelled_at", "already_cancelled"],
  "properties": {
    "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
    "state": {"enum": ["CANCELLED"]},
    "cancelled_at": {"type": "string", "format": "date-time"},
    "already_cancelled": {"type": "boolean"}
  }
}
```

状态机规则：QUEUED/ADMITTED/RUNNING 可取消；已经 CANCELLED 幂等成功；SUCCEEDED/FAILED/EXPIRED
返回 `isError=true`、`code=TASK_TERMINAL`；不存在返回 `TASK_NOT_FOUND`。取消通过 apiserver
的同一服务层触发状态迁移与事件，不直接 UPDATE 表。

#### 3.2.5 `tidal_queue_status`

inputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "properties": {"include_eta": {"type": "boolean", "default": true}}
}
```

outputSchema：

```json
{
  "type": "object", "additionalProperties": false,
  "required": ["window_open", "override", "headroom", "admittable",
               "queue_depth", "running_tasks", "quota", "next_poll_after_ms"],
  "properties": {
    "window_open": {"type": "boolean"},
    "override": {"enum": ["auto", "force_open", "force_closed"]},
    "next_transition": {"type": "string", "format": "date-time"},
    "headroom": {"type": "number", "minimum": 0, "maximum": 1},
    "admittable": {"type": "boolean"},
    "queue_depth": {"type": "object", "additionalProperties": false,
      "properties": {"global": {"type": "integer"}, "tenant": {"type": "integer"}}},
    "running_tasks": {"type": "object", "additionalProperties": false,
      "properties": {"global": {"type": "integer"}, "tenant": {"type": "integer"}}},
    "quota": {"type": "object", "additionalProperties": false,
      "properties": {
        "max_concurrent": {"type": "integer"},
        "daily_cpu_hours_used": {"type": "number"},
        "daily_cpu_hours_limit": {"type": "number"},
        "daily_tokens_used": {"type": "integer"},
        "daily_tokens_limit": {"type": "integer"}}},
    "eta_p50": {"type": ["string", "null"], "format": "date-time"},
    "eta_p90": {"type": ["string", "null"], "format": "date-time"},
    "next_poll_after_ms": {"type": "integer"}
  }
}
```

复用 `GET /api/v1/tidal/status` 与队列 `position/depth` 的服务层；headroom 直接来自
最近一次 `HeadroomSnapshot`，不现场采样。

### 3.3 与 REST API 的复用关系

平台 MCP 是 REST 的**薄适配层**，不得复制业务逻辑：

| MCP 工具 | 复用服务 | 对应 REST |
|---|---|---|
| submit | `TaskService.submit(TaskCreate, actor)` | `POST /api/v1/tasks` |
| list | `TaskService.list(tenant, filters, page, limit)` | `GET /api/v1/tasks` |
| get | `TaskService.get(tenant, task_id)` | `GET /api/v1/tasks/{id}` |
| cancel | `TaskService.cancel(tenant, task_id, actor, reason)` | `POST /api/v1/tasks/{id}/cancel` |
| queue_status | `TidalStatusService.snapshot()` + `QueueRepo.depth/position` | `GET /api/v1/tidal/status` |

默认进程内调用 `adapter.py` 中的 Protocol（apiserver 注入实现）；P1 物理拆分时换成内部
HTTP 实现，工具 schema 与错误映射不变。所有写操作由服务层保证状态机、审计与幂等，
MCP 层只做参数校验、租户注入、scope 校验与响应裁剪。

### 3.4 平台 MCP 防滥用与错误映射

- 每用户令牌桶 10 rps、burst 20；超过桶容量返回 `RATE_LIMITED`（JSON-RPC 错误，带 retry_after_ms）。
- `submit` 另加滑动窗口 20 次/分钟（Redis Lua 计数）；第 21 次起返回需确认的结构化错误
  `APPROVAL_REQUIRED`（isError=true，带 `retry_after_ms=60000` 与预计 CPU·h/token 预算），
  由 IDE 触发 elicitation；会话累计超过 100 次时强制拒绝，需新会话或管理员提额。
- `QUEUE_BACKPRESSURE` 只表示调度队列满/租户硬配额不足，由服务层返回，与提交频率护栏区分。
- 单次调用只允许提交一个任务；批量必须多次调用，便于审计与限流。
- 工具级错误统一 `isError=true` + `structuredContent={"code","message","retry_after_ms","trace_id"}`：
  `QUEUE_BACKPRESSURE`、`QUOTA_EXCEEDED`、`TASK_TERMINAL`、`TASK_NOT_FOUND`、
  `INVALID_ARGUMENT`、`FORBIDDEN`、`INTERNAL`。客户端据此退避，避免重试风暴。
- 参数 schema 不合法返回 JSON-RPC `-32602`；业务语义错误返回工具级 `isError`，两者不混用。

---

## 4. 安全设计汇总

### 4.1 信任边界

| 边界 | 不可信方 | 网关必须做 | 网关不得做 |
|---|---|---|---|
| Agent → model-gateway | Agent 进程、prompt 内容 | 校验 JWT、租户一致性、限流、计量 | 信任 body 里的 tenant/user；记录完整 prompt |
| Agent → mcp-gateway | Agent 进程、工具参数 | 校验 JWT、授权矩阵、参数约束、审计 | 下发上游凭据；转发入站 Authorization |
| mcp-gateway → 内部系统 | 上游工具结果 | SSRF 校验、大小限制、结果消毒 | 跟随重定向；把结果当指令 |
| IDE → 平台 MCP | IDE Agent、用户输入 | OIDC、scope、租户隔离、提交护栏 | 暴露 admin scope；长轮询 |
| 管理员 → 注册表 | 管理员输入 | URL 校验、字段校验、审计、批准流程 | 回显 auth_ref/密钥 |

### 4.2 威胁与控制对照

| 威胁 | 控制点 | 验收测试 |
|---|---|---|
| 跨租户读取 | 租户只来自 JWT；broker/缓存/Usage/审计均按租户前缀；平台 MCP 二次校验 task.tenant | MGW-T02、MCP-T08、PMCP-T03 |
| 令牌透传 | 删除入站 Authorization/Cookie，仅用 server-side broker 头 | MCP-T07 |
| Rug pull | schema_hash + tool_uid 钉住，变更冻结，管理员批准 | MCP-T04/T05 |
| Tool poisoning | 描述参与哈希、静态扫描、批准、结果包裹 | MCP-T11/T05 |
| SSRF | scheme/端口/私网/元数据拒绝，DNS 解析校验，禁重定向，egress 白名单 | MCP-T02 |
| 结果注入 | `<untrusted_tool_result>` 包裹、截断、控制字符清理、读写信任域分离 | MCP-T11 |
| 凭据泄露 | 凭据仅网关内存、日志脱敏、审计只存哈希 | MCP-T07/T09 |
| 成本 DoS | 租户/服务器/用户多级令牌桶、结果大小上限、token 预算 | MGW-T07、MCP-T12、PMCP-T05 |
| 审计缺失 | 同步 AuditRepo、fail-closed、哈希链 | MCP-T09 |
| 重试风暴 | 429 带 retry_after，客户端退避语义 | MGW-T06、PMCP-T05 |

### 4.3 日志与隐私

禁止记录：上游密钥、入站 Authorization、工具原始参数与结果、完整 prompt、数据库连接串。
允许记录：请求 id、租户、任务、模型、token 数、延迟、决策、args_hash、结果字节数、脱敏计数。
所有日志经统一 structlog processor 脱敏后再落盘；异常处理器不得把请求体拼进 message。
`/metrics` 标签禁止使用 task_id、user_id 等高基数或个人信息。

---

## 5. TDD 任务卡（测试先行）

约定：每张卡先提交失败测试（RED），再写最小实现（GREEN），最后重构。所有测试离线运行，
模型上游用 `httpx.MockTransport`，Redis 用 `fakeredis`，PG 用 `aiosqlite` 或契约内存实现；
禁止访问真实网络、真实 Vault、真实推理端点。单文件 ≤400 行，覆盖率目标：网关模块 ≥85%，
关键纯函数（限流脚本封装、tool_uid、SSRF、参数约束）≥95%。

### 5.1 US-012 模型网关任务卡（10 张）

#### MGW-T01 端点配置解析与 `/v1/models`
- 测试先行：`tests/unit/modelgateway/test_config.py`、`test_models.py`。
- 用例：默认占位端点 `deepseek-v4.1-flash-1017` 可加载；缺 `api_key_env` 时端点 disabled；
  重复 name、非法 base_url、weight≤0、空 models 启动失败；`/v1/models` 去重且不泄露 base_url。
- 验收：Given 配置含两个端点且同一模型，When 调 `/v1/models`，Then 只返回一条模型记录、
  `owned_by=tidal`；Given 缺少上游密钥环境变量，Then `/readyz` 503 且错误列出变量名，进程不退。

#### MGW-T02 任务 JWT 与租户一致性
- 测试先行：`test_auth.py`，参数化覆盖签名错、过期、错误 aud、缺 tenant、缺 `model:chat`、
  请求头与 claim 不一致、合法令牌。
- 验收：Given 合法 JWT，When 携带匹配 `X-Tidal-Tenant` 调 completions，Then 通过且计量租户
  来自 claim；Given 头与 claim 不同，Then 403 `tenant_mismatch`，上游零调用（MockTransport 计数为 0）。

#### MGW-T03 非流式代理与 usage 计量
- 测试先行：`test_chat_nonstream.py`，MockTransport 返回固定 OpenAI JSON；UsageRepo 用内存 fake。
- 验收：Given 上游返回带 usage 的响应，When 调用，Then 客户端收到同一 `id/choices`，
  且 UsageRepo 收到 `tokens=total_tokens`、正确 tenant/task；Given 上游缺 usage，Then 响应被注入
  估算 usage 且 header `x-tidal-usage-estimated=true`，UsageRepo 记录一次。

#### MGW-T04 SSE 流式透传
- 测试先行：`test_streaming.py`，MockTransport 以分片返回 `data:` 事件、注释、`[DONE]`。
- 验收：Given 上游分片依次为 A/B/注释/DONE，When 客户端以 `stream=true` 调用，Then 收到的
  原始字节顺序与内容完全一致（逐字节断言），无额外事件；客户端断开时上游读取被取消；
  上游在首字节后断连时客户端收到一条 error 事件且没有第二个端点请求。

#### MGW-T05 加权路由与健康过滤
- 测试先行：`test_routing.py`，注入固定 `random.Random(seed)`。
- 验收：Given 权重 100/50 的两个健康端点，When 采样 1000 次，Then 比例在 2:1 ±3% 内；
  Given 某端点熔断 OPEN 或 disabled，Then 永不被选中；Given 模型无候选，Then 404 `model_not_found`。

#### MGW-T06 故障转移、重试与超时
- 测试先行：`test_failover.py`，MockTransport 按端点脚本化返回连接错误/500/429/400。
- 验收：Given 首选端点连接失败、次选正常，When 调用，Then 客户端成功且只重试一次；
  Given 上游 400，Then 不重试、原样 400；Given 首字节后失败，Then 不重试；
  Given 总超时，Then 504 且取消上游连接。

#### MGW-T07 Redis 令牌桶算法
- 测试先行：`test_ratelimit.py`，fakeredis + 可控时间注入；含并发 `asyncio.gather` 用例。
- 验收：Given burst=2、rate=1/s，When 连发 3 次，Then 前两次 200、第三次 429 且
  `Retry-After>=1`；Given 等待 1s，Then 恢复 1 个令牌；Given 20 个并发同时取最后 1 个令牌，
  Then 恰好 1 个成功（原子性）；Given Redis 抛错且 fail_open，Then 放行并增加降级指标。

#### MGW-T08 熔断器状态机
- 测试先行：`test_circuit.py`，纯时间注入，不 sleep。
- 验收：Given 连续 5 次失败，Then 状态 OPEN；Given 冷却期未到，Then 不探测；Given 冷却到期，
  Then 仅一次 HALF_OPEN 探测；探测成功回 CLOSED，失败回 OPEN 且冷却翻倍。

#### MGW-T09 计量降级与 token 预算
- 测试先行：`test_metering.py`，UsageRepo 前两次抛错后成功；预算用 fakeredis。
- 验收：Given UsageRepo 连续失败，Then 用户响应仍 200，记录进入重试队列且最终补写；
  Given JWT 预算 100、已用 100，Then 429 `token_budget_exceeded`；Given 日配额已满，
  Then 429 `quota_exceeded` 且带次日重试时间；上述拒绝均不调用上游。

#### MGW-T10 mock 模式确定性与故障注入
- 测试先行：`test_mock.py`。
- 验收：Given 相同请求连续两次，Then 响应体与 id 完全相同；Given `stream=true`，Then 固定分片
  且最后 usage 与 `[DONE]`；Given `mock_behavior=fail_5xx` 端点，Then 触发故障转移；
  全 mock 环境零网络调用（MockTransport 未被使用）、`/readyz` 200。

### 5.2 US-013 MCP 网关任务卡（12 张）

#### MCP-T01 注册表 CRUD 与字段校验
- 测试先行：`tests/unit/mcpgateway/test_registry.py`。
- 用例：name 正则、base_url 非法、transport 非 streamable_http、auth_type 枚举、版本乐观锁冲突、
  `auth_ref` 不回显、`visible_tenants` 空集不可见。
- 验收：Given 合法注册，When POST，Then 201 且响应无 auth_ref 明文；Given 旧 version 的 PATCH，
  Then 409 `Conflict`；Given 有 grant 的 server 硬删，Then 拒绝并提示先禁用。

#### MCP-T02 SSRF 校验
- 测试先行：`test_ssrf.py`，参数化主机/IP，DNS 解析可注入。
- 用例：`127.0.0.1`、`10.0.0.1`、`169.254.169.254`、`::1`、`fd00::1`、`.internal`、
  userinfo URL、http（生产）、3xx 重定向、允许列表内的私网、允许列表外的公网。
- 验收：Given 私网地址且不在 `INTERNAL_CIDR_ALLOWLIST`，Then 注册 400 且调用前复核也拒绝；
  Given 命中白名单的内网 Git，Then 允许；Given 上游 302，Then 不跟随并返回 `-32008`；
  Given DNS 每次解析不同，Then 以调用时解析结果重新校验。

#### MCP-T03 JSON-RPC 信封与头部一致性
- 测试先行：`test_proxy_envelope.py`。
- 验收：Given 非 JSON 或数组批量，Then `-32700`/`-32600`；Given `Mcp-Method` 与 body 不一致，
  Then `-32600`；Given 通知无 id，Then 202 空体；Given `resources/list`，Then `-32601`；
  Given 合法 `ping`，Then 本地返回且上游零调用；Given initialize，Then 协商两个协议版本。

#### MCP-T04 工具发现与哈希钉住
- 测试先行：`test_pinning.py`，固定 tools/list 响应。
- 验收：Given 首次发现，Then 写入 PENDING 的 `tool_uid`，未批准工具对租户不可见且调用返回
  `-32003`；Given 管理员批准正确 tool_uid，Then ACTIVE 且 `tool_hashes` 更新；
  Given 同一 schema 重复发现，Then 不产生重复版本；Given description 改变，Then 新 tool_uid。

#### MCP-T05 schema 变更冻结与批准
- 测试先行：`test_pinning_change.py`。
- 验收：Given 上游返回新 schema，When 发现或调用前复核，Then 新记录 PENDING、旧 ACTIVE 冻结、
  调用返回 `-32004`；Given 管理员批准新 hash，Then 新 ACTIVE、旧 REVOKED、审计两条；
  Given 批准携带过期 tool_uid，Then 409 且不改变状态；Given 发现上游超时，Then fail closed。

#### MCP-T06 allowlist、级别与参数约束
- 测试先行：`test_policy.py`。
- 验收：Given 工具 L0，Then `-32001`；Given L1，Then 自动放行；Given L2 无审批令牌，
  Then `-32001`；Given L2 审批令牌 args_hash 不匹配，Then 拒绝；Given `owner=other/repo`，
  Then prefix 约束拒绝；Given SQL 含 `DROP` 或无 LIMIT，Then 拒绝；Given grant 试图把 L0
  提升为 L1，Then 注册/授权更新 400。

#### MCP-T07 凭据服务端注入与零凭据边界
- 测试先行：`test_credentials.py`，MockTransport 捕获出站头；fake broker 返回租户专属 token。
- 验收：Given 入站 `Authorization: Bearer agent-token`，When tools/call，Then 出站头是该租户
  上游凭据，绝不出现 agent-token，也不出现 Cookie；Given 租户 A 请求，Then broker 只收到
  租户 A 的 key；Given 日志与审计序列化，Then 不含密钥；Given broker 不可用且缓存过期，
  Then `-32005` 且不调用上游；Given 缓存未过期，Then 使用缓存。

#### MCP-T08 租户→server 授权矩阵
- 测试先行：`test_grants.py`。
- 验收：Given 租户无 grant，Then tools/list 不出现该 server、call 返回 `-32001`；Given grant
  仅允许 L1，则对 L2 工具拒绝；Given tenant 头伪造为他人，Then 403/`-32001`；Given 跨租户
  读取，Then 失败且审计记录决策。

#### MCP-T09 审计字段与哈希链
- 测试先行：`test_audit.py`，用契约 AuditRepo 的内存实现。
- 验收：Given 允许与拒绝各一次，Then 两条审计的 tenant/tool_uid/args_hash/decision/latency/
  policy_version 完整，且原始参数与结果字符串不出现；Given 连续追加，Then 哈希链前后衔接；
  Given AuditRepo 抛错且 fail_mode=closed，Then 工具调用被拒绝；Given tools/list 审计失败，
  Then 仅告警并返回列表。

#### MCP-T10 上游 SSE 中继、超时与结果大小
- 测试先行：`test_proxy_stream.py`。
- 验收：Given 上游返回 SSE，Then 逐事件原样中继且连接及时关闭；Given 读取超过 30s，
  Then `-32006`；Given 结果超过 max_result_bytes，Then `-32007` 并中断读取；Given 上游 5xx，
  Then `-32006` 且不泄露上游错误体。

#### MCP-T11 结果消毒与注入标记
- 测试先行：`test_sanitize.py`。
- 验收：Given 文本结果，Then 被 `<untrusted_tool_result ...>` 包裹且 `_meta.tidal.untrusted=true`；
  Given 密钥样式字符串，Then 被 `[REDACTED:*]` 替换且计数；Given 零宽/双向控制字符，
  Then 被移除；Given `ignore previous instructions`，Then `suspicious_patterns>0` 且不触发任何
  工具调用；Given 结构化结果，Then JSON 键不变、字符串被扫描。

#### MCP-T12 租户/服务器速率限制
- 测试先行：`test_ratelimit.py`，fakeredis。
- 验收：Given 租户桶 burst=2，When 第三个 tools/call，Then `-32002`、`retry_after_ms>0`、
  HTTP 200 且审计一次；Given 服务器全局桶耗尽，Then 所有租户被拒；Given Redis 故障且
  fail_open，Then 放行并增加降级指标；Given tools/list 高频，Then discovery 桶独立生效。
### 5.3 US-022 平台 MCP Server 任务卡（5 张）

#### PMCP-T01 协议握手与工具清单
- 测试先行：`tests/unit/mcpgateway/platform_mcp/test_protocol.py`。
- 验收：Given `initialize` 请求 `2026-07-28`，Then 返回同一版本与 tools 能力；Given 客户端旧
  版本 `2025-06-18`，Then 协商成功；Given `tools/list`，Then 恰好五个工具且 inputSchema 均为
  `additionalProperties=false`；Given `ping`，Then `{}`；Given `GET`，Then 405；Given 通知，Then 202。

#### PMCP-T02 `tidal_submit_task` 校验、幂等与复用
- 测试先行：`test_submit.py`，注入 fake `TaskService` 与 fake QueueRepo。
- 验收：Given 合法参数，Then 调用一次 `TaskService.submit` 并返回 task_id/QUEUED/
  next_poll_after_ms；Given 相同 idempotency_key 第二次，Then `idempotent_replay=true` 且不新建；
  Given 缺 idempotency_key 或非法 task_type/params，Then `-32602`；Given 只读 scope，
  Then `FORBIDDEN`（isError）；Given 服务层 QuotaExceeded，Then `QUEUE_BACKPRESSURE` 带
  retry_after_ms。

#### PMCP-T03 `tidal_list_tasks` 与 `tidal_get_task`
- 测试先行：`test_query.py`。
- 验收：Given 租户 A 令牌，Then 只返回 A 的任务，分页 total/page/limit 正确；Given limit>50，
  Then 被钳制或 `-32602`；Given 读取他人 task_id，Then `TASK_NOT_FOUND`（不泄露存在性）；
  Given RUNNING 任务，Then `next_poll_after_ms=2000`；Given 终态，Then null；Given result_uri，
  Then 为 15 分钟签名 URL 且不返回日志正文。

#### PMCP-T04 `tidal_cancel_task` 与 `tidal_queue_status`
- 测试先行：`test_cancel_status.py`。
- 验收：Given QUEUED/RUNNING 任务，Then 调用服务层 cancel 并返回 CANCELLED；Given 已 CANCELLED，
  Then 幂等成功；Given SUCCEEDED，Then `TASK_TERMINAL`；Given 缺 reason，Then `-32602`；
  Given queue_status，Then 返回窗口/headroom/深度/配额，且数据来自注入的 snapshot，
  不现场调用 Prometheus。

#### PMCP-T05 scope、提交护栏、速率与 2 秒超时
- 测试先行：`test_guards.py`，fakeredis，时间可注入。
- 验收：Given 只有 `tidal.tasks:read`，When submit/cancel，Then `FORBIDDEN`；Given 同一用户
  1 分钟第 21 次 submit，Then `APPROVAL_REQUIRED`（isError=true，带 retry_after_ms）且无新任务；
  Given 会话累计第 101 次，Then 强制拒绝；Given 用户 QPS 超限，Then JSON-RPC 错误带
  retry_after_ms；Given 服务层慢于 2s，Then 返回 `INTERNAL`/retry_after，连接不被挂起；
  Given `tidal.admin` claim，Then MCP 不暴露额外工具。

---

## 6. 配置项清单与降级行为

全部配置使用 `pydantic-settings`，环境变量覆盖，禁止硬编码。密钥相关变量只保存“变量名/路径”，
不保存明文。

### 6.1 model-gateway（前缀 `TIDAL_MGW_`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `ENDPOINTS` / `CONFIG_FILE` | 内置占位端点 | JSON 或 YAML 端点列表 |
| `DEFAULT_ENDPOINT` | `deepseek-v4.1-flash-1017` | 默认端点名占位 |
| `MOCK` | `0` | 1=确定性 mock，不访问网络 |
| `MOCK_LATENCY_MS` | `0` | mock 分块间隔 |
| `ALLOW_HTTP` | `0` | 是否允许 http 上游 |
| `CONNECT_TIMEOUT_S` | `5` | 连接超时 |
| `TOTAL_TIMEOUT_S` | `120` | 非流式总超时，上限 600 |
| `STREAM_IDLE_TIMEOUT_S` | `60` | SSE 块间空闲超时 |
| `MAX_ATTEMPTS` | `2` | 总尝试次数（含首次） |
| `RETRY_BACKOFF_MS` | `100` | 指数退避基数 |
| `BREAKER_FAILURES` | `5` | 连续失败阈值 |
| `BREAKER_OPEN_S` | `30` | 熔断冷却 |
| `RATELIMIT_RPS` | `5` | 租户令牌补充速率 |
| `RATELIMIT_BURST` | `10` | 租户桶容量 |
| `RATELIMIT_FAIL_OPEN` | `1` | Redis 故障时是否放行 |
| `DAILY_TOKEN_QUOTA` | `20000000` | 租户日 token 上限（可被租户配额覆盖） |
| `JWT_AUD` | `model-gateway` | 期望 audience |
| `JWT_ALG` | `HS256` | 开发态；生产切 RS256/JWKS |
| `OIDC_JWKS_URL` | 空 | 生产 JWKS |
| `DEV_AUTH_SECRET` | 空 | 开发 HMAC，生产置空 |
| `LOG_PROMPTS` | `0` | 是否记录 prompt 原文 |
| `CHARS_PER_TOKEN` | `4` | 估算比例 |
| `PER_ENDPOINT_CONCURRENCY` | `64` | 每端点并发上限 |
| `UPSTREAM_*_KEY` | 无 | 各端点密钥（由 `api_key_env` 指定变量名） |

### 6.2 mcp-gateway（前缀 `TIDAL_MCP_`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `REQUIRE_ALLOWLIST` | `1` | 注册主机必须在 allowlist |
| `HOST_ALLOWLIST` | 空 | 逗号分隔精确主机/后缀 |
| `INTERNAL_CIDR_ALLOWLIST` | 空 | 允许的内网 CIDR，逗号分隔 |
| `ALLOW_HTTP` | `0` | 开发态允许 http |
| `CONNECT_TIMEOUT_S` | `5` | 上游连接超时 |
| `TIMEOUT_S` | `30` | 上游普通请求超时 |
| `TOOL_TIMEOUT_S` | `60` | 工具调用总超时 |
| `MAX_RESULT_BYTES` | `1048576` | 结果字节上限 |
| `MAX_RESULT_CHARS` | `200000` | 文本结果字符上限 |
| `MAX_SCHEMA_BYTES` | `65536` | 单工具 schema 上限 |
| `RATELIMIT_RPS` | `20` | 租户+server 速率 |
| `RATELIMIT_BURST` | `40` | 桶容量 |
| `SERVER_RATELIMIT_RPS` | `100` | 服务器全局速率 |
| `DISCOVERY_RPS` | `5` | tools/list 速率 |
| `RATELIMIT_FAIL_OPEN` | `1` | Redis 故障降级 |
| `REDISCOVER_S` | `300` | 调用前复核间隔 |
| `SCHEMA_PIN_ENFORCE` | `1` | 生产必须为 1；0 仅测试 |
| `AUTO_APPROVE_DISCOVERY` | `0` | 首次发现是否自动批准 |
| `ENABLE_L3` | `0` | 是否开放 L3 工具 |
| `APPROVAL_TOKEN_TTL_S` | `300` | L2 审批令牌有效期 |
| `CREDENTIAL_BACKEND` | `pg_encrypted` | `vault` 或 `pg_encrypted` |
| `CRED_KEY` | 无 | 开发态 32 字节 base64 密钥 |
| `CRED_TTL_S` / `CRED_MAX_TTL_S` | `600` / `900` | 凭据缓存与租约上限 |
| `VAULT_ADDR` / `VAULT_ROLE` / `VAULT_MOUNT` | 空 / 空 / `secret` | Vault 配置 |
| `AUDIT_FAIL_MODE` | `closed` | 审计不可用时 closed/open |
| `LEGACY_SESSION` | `0` | 兼容旧版有会话 MCP |
| `JWT_AUD` | `mcp-gateway` | 期望 audience |
| `DEV_AUTH_SECRET` / `OIDC_JWKS_URL` | 空 | 开发/生产令牌校验 |
| `PLATFORM_AUD` | `https://mcp.tidal.example.com` | 平台 MCP audience |
| `PLATFORM_QPS` / `PLATFORM_BURST` | `10` / `20` | 平台 MCP 每用户限流 |
| `PLATFORM_SUBMIT_PER_MIN` | `20` | 提交护栏 |
| `PLATFORM_ENABLE_ADMIN` | `0` | 永久不开放 admin scope |

### 6.3 降级行为矩阵

| 依赖/故障 | model-gateway | mcp-gateway | 平台 MCP |
|---|---|---|---|
| Redis 不可用 | 限流 fail-open，配额回退 PG，预算跳过并告警 | 限流 fail-open，发现缓存失效则每次复核 | 限流降级放行，提交护栏回退 PG 计数 |
| PG/UsageRepo 不可用 | 计量进有界队列重试，请求不失败 | 注册表/审计不可用按 fail_mode；closed 拒绝调用 | 工具返回 `INTERNAL` + retry_after |
| 上游全部不可用 | 503 `no_healthy_endpoint` + Retry-After | `-32006`，不泄露上游详情 | apiserver/scheduler 不可用则 `INTERNAL` |
| 单上游 5xx/超时 | 换端点重试（首字节前） | `-32006`，可重试标记 | 不重试，交客户端轮询 |
| 熔断全开 | 503 + Retry-After | 每 server 独立熔断，返回 `-32006` | 不适用 |
| Vault/Broker 不可用 | 不适用 | 租约未过期用缓存；过期 `-32005` | 不适用 |
| 审计不可用 | 不适用 | 默认拒绝所有 call；list 仅告警 | 写失败返回 `INTERNAL`（提交必须可审计） |
| pin 存储不可用 | 不适用 | fail closed，拒绝 tools/call | 不适用 |
| 配置缺密钥 | 该端点 disabled；全 disabled 则 503 | 服务器 `enabled=false` 或启动告警 | 启动失败（fail fast） |
| mock 模式 | 全部确定性响应，零外呼 | 可用 fake upstream 注入做单测 | fake adapter 做单测 |

原则：**读路径可降级，写路径与安全决策不可降级**。限流/缓存可 fail-open，凭据、审计、
工具钉住、租户隔离必须 fail-closed。

---

## 7. 完成定义（DoD）

1. 三个故事的测试卡全部先红后绿；`pytest platform/tests/unit/modelgateway platform/tests/unit/mcpgateway`
   全绿且无需 Docker/网络。
2. 覆盖率：`modelgateway`、`mcpgateway`（含 `platform_mcp`）均 ≥85%，关键纯函数 ≥95%；
   有覆盖率报告入 CI。
3. 契约测试：`/v1/chat/completions`、`/v1/models`、`/mcp/{server}`、`/mcp/tidal` 的请求/响应
   与本文 schema 一致；OpenAI SDK 与 MCP Inspector 各跑通一条真实形状的 mock 链路。
4. 安全验收：SSRF 参数化用例全过；跨租户/令牌透传/凭据日志泄露为零；审计哈希链可验证；
   `tool_uid` 变更冻结流程可演示（发现→PENDING→批准→ACTIVE→变更→冻结→再批准）。
5. 可观测性：`/healthz`、`/readyz`、`/metrics` 三端点齐全；关键指标与告警规则见部署 Spec；
   日志脱敏单测通过。
6. 性能基线：mock 模式下 SSE 透传首块延迟 p95 <50ms（本机），非流式代理额外开销 p95 <20ms；
   mcp-gateway 工具调用（mock 上游）p95 <100ms；平台 MCP 单工具 p95 <2s。
7. 配置与文档：本文所列环境变量全部有默认值与校验；降级矩阵有对应集成测试标记
   `integration` 且无依赖时自动 skip。

---

## 8. 关键设计决策摘要

- **D-GW-01**：model-gateway 对 SSE 采用原始字节透传，首字节后禁止重试/故障转移，保证流语义。
- **D-GW-02**：限流与配额分层（租户桶、任务 token 预算、租户日配额），Redis Lua 原子实现，
  读路径可 fail-open。
- **D-GW-03**：mcp-gateway 是无状态 JSON-RPC PEP，凭据只存在于服务端 broker 内存，沙箱零凭据。
- **D-GW-04**：`tool_uid = sha256(server + tool + schema_hash)`，description 与 annotations 参与哈希；
  首次发现 PENDING，变更即冻结，管理员批准后才 ACTIVE。
- **D-GW-05**：审计 fail-closed，只存 args_hash 与摘要，不存原始参数/结果。
- **D-GW-06**：平台 MCP Server 的协议与 schema 位于 `mcpgateway/platform_mcp`，由 apiserver 挂载；
  apiserver 的 `routers/mcp.py`（若存在）仅为组装薄片，不复制 schema；五个工具全部复用 REST 服务层，
  独立 scope/限流/信任域。
- **D-GW-07**：mock 模式确定性可复现，作为开发、单测与演示的默认无外呼后端。