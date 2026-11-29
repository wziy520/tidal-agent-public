# 逻辑审计：model-gateway / mcp-gateway / egress-gateway / distributor / notifier

> 审计日期：2026-11-23
> 范围：`platform/services/{modelgateway,mcpgateway,egressgateway,distributor,notifier}/`（含被其调用的 `platform/tidal/{changeset,distribution,adapters/vault*}.py`）
> 基准：`plans/specs/01a-domain-contract.md` §12/§13、`03-gateways.md`、`09-result-distribution-credentials.md`、`14-product-decisions.md`
> 方法：逐文件阅读真实调用链（不依赖文档断言），并对以下疑点做了可执行验证：
> - httpx 流式响应在 `__aexit__` 后调用 `.json()` 的异常类型（实测 `ResponseNotRead → StreamError → RuntimeError`，不被 `except ValueError` 捕获）
> - 熔断器 half-open 探测落入不可重试 4xx 后的状态机（实测永久卡死）
> - `record_failure(401/403)` 是否真正记账（实测 no-op）
> - `git apply` 是否可写 `.git/hooks`（实测被 git 拒绝，故未升级为 RCE）

## 统计

| 级别 | 数量 | 含义 |
|---|---:|---|
| **P0** | 2 | 阻断/安全/数据丢失，合并前必须修复 |
| **P1** | 11 | 功能/安全控制失效，合并前应修复 |
| **P2** | 18 | 边界/一致性问题，建议修复 |
| **P3** | 12 | cosmetic/可维护性 |

**Top 5 严重异常**
1. **distributor changeset 推送完全绕过凭据 branch scope**（可向未授权/受保护分支写入，违反契约 §13.4 #4）
2. **mcp-gateway 流式工具调用审计 fail-open**（客户端断开或流未消费即无审计，违反 §2.6 fail-closed）
3. **model-gateway 流式上游错误返回 500**（`ResponseNotRead` 未捕获，错误体不再 OpenAI 兼容）
4. **model-gateway 熔断器 half-open 探测遇 4xx 永久卡死**（该端点此后全部 503）
5. **model-gateway 模型别名/端点名未回写 payload**（别名路由到端点，但上游收到别名，真实上游 404）

---

## P0（阻断 / 安全）

### P0-1 分发 changeset 路径绕过凭据的 branch scope
- **文件**：`platform/services/distributor/changeset_io.py:165-208`、`platform/tidal/changeset.py:375-397`、`:305-324`
- **描述**：`select_git_credential(credentials, target.repo, now)` 只按 repo 匹配 scope，**从不校验 `target.base_branch` / `target.head_branch` 是否落在 `scope["branch"]` / `scope["branches"]` 内**；`GitHostChangesetPusher.push` 直接向 `target.head_branch` 执行 `head()/push()/create_merge_request()`。`BatchSpec.head_branch_template` 只做语法校验，不要求 `tidal/` 前缀，也不与凭据 scope 比对。对比：旧单目标路径 `GitPushProxy._ensure_scope`（`gitproxy.py:241-244`）有校验，changeset 新路径缺失。
- **触发场景**：用户持有 `git_push` 凭据，scope 为 `{repo: "org/app", branch: "feature/*"}`。提交 batch spec `{repos:["org/app"], base_branch:"develop", head_branch_template:"main"}`。`base_branch` 与 `head_branch` 仅要求不同；若 `main` 尚不存在则 push **创建 main 分支**；若 `main` 当前 sha 恰等于 `develop` 的 sha（常见于刚合流），push 直接快进写入 main。全程无 scope 校验、无 MR 前拦截。
- **修复**：在 `ChangesetService._execute_one` 选择凭据后、任何网络调用前，断言 `branch_in_scope(target.head_branch, credential.scope)`（base_branch 亦应校验）；`create_plan`/`build_targets` 阶段同样校验，并在 `BatchSpec` 上限制 head 模板前缀。补一条“越权 branch 零网络调用”测试（与 T7 对齐）。

### P0-2 mcp-gateway 流式工具结果审计 fail-open
- **文件**：`platform/services/mcpgateway/delivery.py:127-185`（审计在 `async for` 消费完之后，L168-185）、`:92-95`（提前返回流）
- **描述**：非流式路径在返回结果前同步 `_audit`（L104-108），符合 §2.6 fail-closed；但流式路径把审计放在生成器末尾。`routes._render` 只是把生成器交给 `StreamingResponse`，真正的 `_audit` 在客户端读完流后才执行。若客户端读完前断开、或框架未完整消费生成器（`GeneratorExit`/`CancelledError`），生成器在 `yield` 处被关闭，**`_audit` 永远不会执行**。
- **触发场景**：Agent（或被投毒的沙箱）调用返回 SSE 的 MCP 工具，收到首个事件后立即断开；该次 `tools/call` 在审计链中完全不存在，可无限次重复，绕过“全量调用审计/审计不可用则拒绝”的控制。
- **修复**：流式路径必须在返回响应头之前写入一条**起始审计**（decision=allowed, upstream_status, tool_uid, args_hash），流结束后再追加 result_bytes/redactions 的补充记录（或使用可标记“已完成/中断”的单条记录在 `finally` 写入）；并把 `finally` 放入生成器确保中断也落审计；审计失败时 fail-closed 拒绝开始流。

---

## P1（功能 / 安全控制）

### P1-1 model-gateway：流式上游错误路径抛 `ResponseNotRead` → 500
- **文件**：`platform/services/modelgateway/proxy.py:138-146`、`:217-246`
- **描述**：`open_stream` 在 `session.response.status_code >= 400` 时先 `await session.aclose()`，随后 `raise _status_error(session.response)`；`_status_error` 调用 `response.json()`。真实上游的流式响应此时**未被读取**，`.json()` 抛 `httpx.ResponseNotRead`（`RuntimeError` 子类，非 `ValueError`），绕过 `except ValueError`，向上冒泡成未处理异常。单测用的是已带 content 的 `httpx.Response(...)`，因此未覆盖此路径。
- **触发场景**：客户端 `stream=true`，上游返回 400/403/404/422（不可重试）或重试耗尽后的 5xx；用户收到 FastAPI 500 而不是 OpenAI 兼容错误体（违反 §1.3 HTTP 契约）。
- **修复**：在 `aclose()` 之前构造错误（或先 `await response.aread()` 再解析，受大小上限约束）；或在 `_status_error` 中捕获 `httpx.ResponseNotRead`/`httpx.StreamError` 回退到状态码摘要。补真实流式 transport 的 4xx/5xx 测试。

### P1-2 model-gateway：熔断器 half-open 探测遇不可重试 4xx 后永久卡死
- **文件**：`platform/services/modelgateway/circuit.py:61-70,83-92`、`platform/services/modelgateway/proxy.py:99-105,138-146,184-188`
- **描述**：`allow()` 在 HALF_OPEN 时置 `_probe_in_flight=True`。探测请求若返回 400/404/422 等，`_handle_failure` 返回 False（不重试）→ 直接 `raise _status_error`，**从未调用 `record_success/record_failure`**；`record_failure(4xx)` 本身也因 `status not in RETRYABLE_STATUSES` 提前返回。于是 `_probe_in_flight` 恒为 True、状态恒为 HALF_OPEN。实测：此后 `allow()` 永远 False，`state` 永远 half_open。`_plan` 只过滤 OPEN，HALF_OPEN 仍进候选，`allow()` 拒绝 → `last=None` → 503 `no_healthy_endpoint`。
- **触发场景**：某端点处于 half-open 探测窗口时，恰好有一个用户上报文参数错误（400）或未知路径（404），该进程内该端点永久不可用，直到重启。
- **修复**：任何请求结束（成功或最终失败）都必须解除探测占位。在 `open_stream/complete` 的所有 `raise` 路径与 `finally` 中调用 `breakers.resolve_probe(name, success)`；`record_failure` 对非可重试状态也应释放 `_probe_in_flight`（不计入失败率但解除占用）。

### P1-3 model-gateway：400/401/403 熔断记账缺失（401/403 标记为空操作）
- **文件**：`platform/services/modelgateway/circuit.py:83-85`、`platform/services/modelgateway/proxy.py:184-188`
- **描述**：spec §1.4 要求“401/403 额外标记该端点鉴权异常”，代码 `_handle_failure` 确实对 401/403 调 `record_failure(status)`，但 `record_failure` 第一条判断 `status not in RETRYABLE_STATUSES → return`，401/403 直接被丢弃。实测连续 10 次 401：`state=closed, consecutive=0, window=[]`。因此鉴权配置错误不会触发熔断/告警。
- **触发场景**：上游 API key 过期或被撤销，网关持续 502/403 打满上游并持续失败，而熔断器保持 closed。
- **修复**：为 401/403 定义独立计数/状态（或将其纳入 failure 统计并置 `auth_error` 标记），不要复用“可重试才记账”的分支。

### P1-4 model-gateway：别名/端点名未回写上游 payload
- **文件**：`platform/services/modelgateway/service.py:214,237`、`platform/services/modelgateway/schemas.py:135-140`
- **描述**：`_admit` 解析出 canonical `model`（别名 → 目标模型；端点名 → `models[0]`），但 `payload = request.to_upstream_payload()` 原样保留客户端传入的 `request.model`。上游收到的是别名（如 `default`）或端点名（如 `deepseek-v4.1-flash-1017-b`），而不是端点声明的模型 ID。测试 `test_alias_is_resolved_before_whitelist_and_budget` 只断言响应头，未断言上游 payload。
- **触发场景**：配置 `model_aliases: {default: deepseek-v4.1-flash-1017}`，客户端发 `model:"default"`；真实 vLLM/OpenAI 上游在 `model` 字段不认识 `default` → 404/model_not_found（网关内部路由却以为成功选路）。端点名请求同样错误。
- **修复**：在 `_admit` 返回 canonical 后设置 `payload["model"] = model`（不可变构造新 dict）；补断言 upstream 收到 canonical 的测试（mock handler 检查 `request.json()["model"]`）。

### P1-5 model-gateway：虚拟密钥 token 无法被网关验证，撤销不生效
- **文件**：`platform/services/modelgateway/auth.py:110-149,201-209`、`platform/services/modelgateway/virtual_keys.py:154-158`、`platform/services/apiserver/routers/model_keys.py:44-100`
- **描述**：`issue_task/issue_tenant` 返回 `tvk_...` 明文 token；但 model-gateway 的 `_authenticate` 只接受并 `jwt.decode` Bearer token，`VirtualKeyRegistry.resolve()` 在网关进程里**从未被调用**，也没有任何 `tvk_` → JWT 交换路径。`tidal:key_id` claim 也没有任何签发方。结果是：虚拟密钥无法用于网关（401 invalid_token），`revoke()`（且只级联一层，root 撤销不触达 task key）无法吊销任何已签发 token。
- **触发场景**：runner 拿到 `/internal/v1/model-keys` 下发的 task key，注入 `Authorization: Bearer tvk_...` 调 `/v1/chat/completions` → 401；管理员撤销泄漏 key 后，token 仍可继续使用（若某处被当 JWT 使用）。
- **修复**：二选一并打通：model-gateway 认证支持 `tvk_`（查 registry → 派生 Principal，并校验 parent 链与 `revoked_at`），或 apiserver 用 registry 元数据签发短 TTL JWT（`tidal:key_id/tidal:models/...`）并让 registry 撤销在网关侧可见（Redis 黑名单）。同时让 `revoke` 递归级联并校验父链。

### P1-6 mcp-gateway：流式结果消毒可被绕过
- **文件**：`platform/services/mcpgateway/delivery.py:222-238`（`result` 非 dict → 返回 None）、`:187-220`（L214-215 原样回吐）
- **描述**：`_sanitize_sse_payload` 仅在 JSON 可解析且 `payload["result"]` 是 dict 时消毒；否则返回 `None`，`_sanitize_sse_frame` 把原始 `data:` 行原样转发。上游（可能被 rug-pull 或本身恶意）可发送 `data: {"result":"AKIA... -----BEGIN PRIVATE KEY-----"}`、`data: <非 JSON 文本>` 或把敏感内容放进非 `result` 字段，完全绕过包裹、脱敏（AWS/GitHub/sk-/PEM/JWT）、控制符与双向字符净化、可疑模式计数。
- **触发场景**：注册的 MCP Server 返回流式但非标准 `result` 结构，模型侧收到未加 `<untrusted_tool_result>` 的原文与未脱敏密钥 → prompt injection/数据外泄。
- **修复**：对任何 `data:` 载荷（含解析失败与非 dict）统一降级处理：非预期结构直接丢弃并计 `suspicious_patterns`+审计 reason，或对原始字节做文本级脱敏+包裹后再转发；绝不原样透传未消毒内容。

### P1-7 mcp-gateway：`tools/list` 路径缺少运行时 SSRF 复核
- **文件**：`platform/services/mcpgateway/pipeline.py:94-127`（无 `_ssrf_check`）、`:374-385`；`platform/services/mcpgateway/proxy.py:60-105`（不校验 URL）
- **描述**：spec §2.4/§2.8 要求“注册时与每次调用前”执行 SSRF 校验。`tools/call` 有 `_ssrf_check`（L154），但 `tools/list` → `_credential_headers` → `_proxy.list_tools` → `server.base_url` 全程无校验；`UpstreamProxy.call` 也不校验。注册期校验只在 `RegistryService._validate_base_url`，无法覆盖 DNS rebinding/TOCTOU 与运行期变更。
- **触发场景**：注册时 `mcp.example.com` 解析为公网；之后 DNS 被改指 `169.254.169.254`/内网；租户调用 `tools/list`（或 `tools/call` 内触发的 rediscovery，见 P2-9）即向内网发出请求。
- **修复**：把 `_ssrf_check` 下沉到 `UpstreamProxy.call`（对所有出站统一执行，结果按短 TTL 缓存），或在 `tools_list` 与其隐式发现前显式调用；失败记审计并返回 `-32008`。

### P1-8 distributor：生产装配使用内存分发/文件存储（结果不可持久）
- **文件**：`platform/services/distributor/main.py:178`（`MemoryDistributionStore()`）、`:193`（`MemoryFileStore()`）、`:73-78`（无 `VAULT_MASTER_KEY_REF` 时 `LocalKMS(os.urandom(32))`）
- **描述**：`build_service` 是生产装配入口（`main()` 直接调用），但分发记录与 file_sync 产物都存进程内存；重启后记录状态丢失、file_sync 的 `delivered` 文件不存在（对象存储键 `tenants/...` 未写入）。同时 vault 主密钥为空时使用临时随机密钥：重启后所有已注册凭据 `decrypt` 失败并触发自动吊销（`vault.py:437-447`）。代码有 warning，但默认静默降级。
- **触发场景**：进程滚动重启/副本切换 → 分发幂等失效（重新 push）、file_sync 用户空间文件丢失、所有凭据被批量自动吊销（不可恢复）。
- **修复**：生产改用 PG/对象存储适配器（`PgDistributionRepo` + S3 `put`，键强制 `tenants/<tenant>/users/<owner>/...`）；`vault_master_key_ref` 为空时启动失败（fail-fast），仅显式 dev 开关允许临时密钥。

### P1-9 distributor：file_sync 声明 host 时仍写本地内存，凭据被解密却未使用
- **文件**：`platform/services/distributor/executor.py:200-216`、`platform/services/distributor/filesync.py:71-85`
- **描述**：`_file_dispatch` 在 `target.host` 非空时正确进入 `vault.use(FILE_SYNC)`，但随后调用的 `FileSyncExecutor.execute` 永远写 `MemoryFileStore`，**从不向 host 发送任何内容**，`secret` 被丢弃。与 spec §7“若目标声明 host，则使用 FILE_SYNC 凭据同步到 host”不符。
- **触发场景**：用户在外部文件服务（host=`files.corp.internal`）配置 FILE_SYNC 凭据与目标；系统报告 delivered 且 result_ref=`memory://...`，但外部系统从未收到文件（静默丢件）。
- **修复**：实现外部 FILE_SYNC 适配器（用解密的 secret 发请求），或在未实现前对带 host 的 file_sync 明确失败（`Unsupported`），不得伪报 delivered。

### P1-10 egress-gateway：身份由可伪造请求头/Basic 决定，且内部决策 API 无鉴权
- **文件**：`platform/services/egressgateway/proxy.py:139-180`、`platform/services/egressgateway/routes.py:135-166`
- **描述**：`_identity` 直接信任 `X-Tidal-Uid`/`X-Tidal-Tenant-Id`（或 `Proxy-Authorization: Basic base64(uid:tenant)`），没有任何 mTLS/任务 JWT/服务令牌校验；任何能连到 `0.0.0.0:8443` 的租户 Pod 都可任意声明他人 uid/tenant（审计归因伪造、按租户策略失效）。另 `POST /internal/v1/egress/check` 完全无鉴权，任意可达者可提交大 body（base64）触发 DNS 解析、策略计算并写入（可能 fsync 的）审计链，形成 DoS/审计污染。
- **触发场景**：被攻破的沙箱直接连 egress proxy，伪造 `X-Tidal-Uid: ceo`；或对内网 API 大量 POST 检查请求打满审计磁盘。
- **修复**：代理侧要求客户端携带平台任务 JWT（CONNECT 用 `Proxy-Authorization: Bearer`）并验签派生身份；或仅监听 localhost/由 NetworkPolicy 限源并 mTLS。`/internal/v1/egress/check` 增加服务令牌（hmac.compare_digest）与 body 上限。

### P1-11 mcp-gateway：L2/L3 审批令牌不绑定用户主体
- **文件**：`platform/services/mcpgateway/policy.py:135-173`
- **描述**：spec §2.4.2 要求审批 JWT claims 含 `sub`；`ApprovalVerifier.verify` 只校验签名、`aud`、`exp`、`tool_uid`、`args_hash`、`level`（L3 才看 approvers），**从不校验 `sub == 当前调用者 uid`**。任意持有合法审批 token 的人（如另一用户/被泄漏的 token）可重放同一工具+同一参数调用；审批语义从“用户确认此调用”退化为“任何知情者的一次性票据”。
- **触发场景**：用户 A 在 IDE 确认后审批 token 出现在前端日志/剪贴板；用户 B 原样重放 `X-Tidal-Approval-Token` 执行 L2 写操作，审计显示为 B 操作但审批属于 A。
- **修复**：`verify` 增加 `expected_subject` 参数并校验 `claims["sub"]`；L3 的 approvers 也应至少包含 subject 或显式双人。补跨用户重放测试。

---

## P2（边界 / 一致性）

### P2-1 model-gateway：预算 fail_mode=open 在熔断 OPEN 时被忽略
- **文件**：`platform/services/modelgateway/budget.py:120-122`、`platform/services/modelgateway/quota.py:88-90`
- **描述**：`MultiBudgetGuard.check` / `TokenBudgetGuard.check` 在 `breaker.allow()` 为 False 时直接返回 `_unavailable()`，无视 `_fail_mode == "open"`；而读失败分支才尊重 fail_mode。开发/降级开关行为不一致。
- **修复**：熔断放行分支同样按 fail_mode 返回 `BudgetResult(True)`，并单独计 `budget_breaker_open`。

### P2-2 model-gateway：错误响应中已产生的 usage 不计量
- **文件**：`platform/services/modelgateway/service.py:210-231`
- **描述**：spec §1.6 要求“成功或失败但已产生 usage 的调用都写一条计量”。`complete()` 只在成功路径调用 `_meter`；`_executor.complete` 抛错时上游可能已返回带 `usage` 的错误体（部分上游 400/429 带 usage），但这些 token 不计费。
- **修复**：`OpenAIError` 携带可选 usage，或 executor 返回“失败但可解析 body”的结果供 service 计量。

### P2-3 model-gateway：`_relay` finally 中先 metering 后 clacose，异常/取消时泄漏上游连接
- **文件**：`platform/services/modelgateway/service.py:441-445`
- **描述**：`finally: await self._meter(...); await session.aclose()`。若 `_meter` 抛异常（自定义 metrics/clock 出错）或任务被取消，`session.aclose()` 不执行，上游流连接与 httpx 资源泄漏。
- **修复**：嵌套 `try/finally` 保证 `aclose()` 必执行；metering 自身吞异常（UsageMeter 已吞，budget 已吞，但 metrics/clock 未保证）。

### P2-4 model-gateway：每端点 `max_attempts` 与全局计划截断导致“同端点重试”基本失效
- **文件**：`platform/services/modelgateway/proxy.py:37-45`、`platform/services/modelgateway/config.py:42`
- **描述**：`build_attempt_plan` 先放每个端点一次，再追加每端点重试，最后截断到全局 `max_attempts`（默认 2）。多端点时永远无法重试同一端点；`EndpointConfig.max_attempts` 实际不可达。
- **修复**：明确语义（全局次数 vs 每端点次数），或按 `min(剩余预算, endpoint.max_attempts)` 交织；补多端点重试测试。

### P2-5 model-gateway：`per_endpoint_concurrency` 配置未被使用
- **文件**：`platform/services/modelgateway/config.py:62`、`platform/services/modelgateway/service.py`
- **描述**：没有每端点并发信号量；spec §1.3.2 #5 要求流结束/断开时释放并发名额。上游过载时无背压，可被单租户打满。
- **修复**：在 `ProxyExecutor` 增加 `asyncio.Semaphore(per_endpoint_concurrency)`，覆盖完整流生命周期（断开即释放）。

### P2-6 model-gateway：usage 估算头可能撒谎
- **文件**：`platform/services/modelgateway/service.py:242-245,467-469`
- **描述**：`x-tidal-usage-estimated` 仅依据客户端是否请求 `include_usage` 判断；若请求了但上游未返回 usage（或流中断），实际写入的是估算值，响应头仍为 `false`。
- **修复**：流结束后无法改头；至少在不支持 usage 的端点配置或流式无 usage 事件时，改由 `_relay` 结束时记录日志/metric；或在开始前保守置 `true`。

### P2-7 mcp-gateway：请求体无大小上限
- **文件**：`platform/services/mcpgateway/routes.py:60`（`await request.body()`）
- **描述**：未做 Content-Length/增量读取上限；恶意租户可 POST 超大 JSON 造成网关内存/CPU 压力（model-gateway 已有 1 MiB 限制，mcp 无）。
- **修复**：复用增量读取 + 上限（如 1–4 MiB），超限返回 JSON-RPC `-32600`/HTTP 413。

### P2-8 mcp-gateway：L2/L3 审批要求按 server allowlist 而非 effective level
- **文件**：`platform/services/mcpgateway/pipeline.py:296`
- **描述**：`required_level = LEVELS.index(server.tool_allowlist.get(tool_name, "L0"))`，忽略租户 `grant.tool_levels` 降级后的 effective level（`resolve_level` 已算出但未使用）。租户把 L2 降为 L1 后仍被强制要审批（过度收紧）；与授权矩阵语义不一致。
- **修复**：使用 `resolve_level(...).level` 计算 required_level（或明确产品决策“审批按 server 固有风险”并写文档）。

### P2-9 mcp-gateway：凭据获取与 pinning/隐式发现发生在限流之前
- **文件**：`platform/services/mcpgateway/pipeline.py:161-166,187-211,412-433`
- **描述**：`_prepare`（policy、credential fetch、`ensure_fresh` 可能触发上游 `tools/list`）在 `_enforce_rate_limit` 之前；超限租户仍可驱动上游发现/凭据读取。且 `tools/call` 内的 rediscovery 不走 `mcp:disc` 桶（仅显式 `tools/list` 走）。
- **修复**：先做调用级限流（拒绝不消耗上游资源），再取凭据/发现；隐式发现也计入发现桶。

### P2-10 mcp-gateway：`mint_jit_token` 的三重绑定缺少调用方 owner
- **文件**：`platform/tidal/adapters/vault.py:177-200,336-401`
- **描述**：`mint_jit_token` 以 `owner_uid=None` 调 `_authorise`，只依赖“cred_id + task_id 的窗口 owner == credential.owner_uid”。任何能调用该方法的内部组件，知道他人 cred_id 与其任一在窗任务 id 即可为其签发 JIT token（无需声明/校验调用者 owner）。
- **修复**：签名增加 `owner_uid`（或调用方 subject）参数并走与 `use()` 相同的三重绑定；至少校验调用方服务身份与 task/cred owner 一致。

### P2-11 distributor：planner 在 scope 缺键时跳过 webhook/file 路径校验
- **文件**：`platform/services/distributor/planner.py:156-166`
- **描述**：`if isinstance(prefix, str) and not path_within(...)`：当凭据 `scope` 没有 `path_prefix`（未按 `validate_scope` 注册或被迁移数据）时整段校验跳过，webhook 允许任意 path、file_sync 允许任意前缀。`validate_scope` 只在注册时强制，历史/异常数据可绕过。
- **修复**：缺省即拒绝（`prefix` 非 str → `ValidationError`），与“默认拒绝”一致。

### P2-12 distributor：legacy retry 绕过 ABAC 策略门
- **文件**：`platform/services/distributor/service.py:110-111`
- **描述**：`retry(record_id)` 直接 `executor.execute`，不调用 `_authorise_dispatch`；而 `distribute()`/`distribute_many()` 都会。任务 owner 的 data_level/BU/export 策略在重试时不被复核（如任务完成后策略收紧、或凭据/组织变更）。
- **修复**：retry 前按 `record.task_id` 重新执行分发策略门（与 distribute 一致），失败则拒绝。

### P2-13 distributor：changeset 执行要求进程内 preview 缓存
- **文件**：`platform/services/distributor/changeset.py:245-251`、`:115`
- **描述**：`execute` 从 `self._previews` 读预览；多副本时 preview 在 A、execute 打到 B → `Conflict("preview_required")`；重启后已预览计划不可执行。预演本应是可持久化状态。
- **修复**：将 PlanPreview 持久化到 `ChangesetRepo`（与 plan state 一起），execute 读取持久化预览并校验 TTL。

### P2-14 distributor：changeset execute 无并发互斥，可能重复推送
- **文件**：`platform/services/distributor/changeset.py:235-296`
- **描述**：只靠 `Memory/PgChangesetStore.save_*` 的 `updated_at` 单调检查，但两次并发 `execute` 都从同一 `updated_at` 起步时（PREVIEWED→EXECUTING）可能都通过；随后对同一 changeset 双 `push`。legacy executor 有进程内锁，changeset 路径没有。
- **修复**：以状态 CAS（`state PREVIEWED/PARTIAL/FAILED → EXECUTING` 条件更新）或计划级分布式锁（Redis `SET NX`）保证单执行者。

### P2-15 distributor：LocalGitHost 在 base_sha=None 且分支已存在时不回退 MR
- **文件**：`platform/services/distributor/gitlocal.py:129-154,197-203`
- **描述**：`push` 仅在 `base_sha is not None and current is not None and current != base_sha` 时返回 conflict。若 head() 时分支不存在（base_sha=None），但 push 前被他人创建（竞态）或 branch 实际存在而 head 读取失败，`git push` 非快进会以 `check=True` 抛 `UpstreamError`，而不是返回 conflict → 不触发 MR 回退，记录 failed。
- **修复**：把 `git push` 置于 `check=False`，识别 non-fast-forward（stderr/`--porcelain`）→ 返回 `PushOutcome(conflict=True)`；或 push 前二次确认 ref 状态。

### P2-16 distributor：成功 push 后 MR 创建失败被标 failed，分支已落地
- **文件**：`platform/services/distributor/changeset_io.py:198-208`
- **描述**：`GitHostChangesetPusher.push` 先 push 成功，再 `create_merge_request`；后者失败（上游 5xx/超时）时异常上抛，`_execute_one` 标 failed。此时远端分支已创建/更新，重试会再次 push（可能 conflict）再建 MR，产生重复分支/重复 MR。
- **修复**：把“push 成功”作为独立可恢复状态记录（commit_sha 已得），MR 创建失败单独重试同一 MR 而不重推；或先建 draft MR（若宿主支持）再推。

### P2-17 egress-gateway：明文 HTTP 转发丢弃 query string
- **文件**：`platform/services/egressgateway/proxy.py:395,412-424,426-448`、`platform/services/egressgateway/fqdn.py:68-86`
- **描述**：`ParsedDestination` 只保存 `path`（`parts.path or "/"`），`_upstream_request` 使用 `parsed.path`，**`?query` 被丢弃**。DLP、path allowlist 与审计也只看到无 query 的 path。
- **触发场景**：`GET http://api.corp.internal/search?q=secret` → 上游收到 `GET /search`，请求语义改变（错误结果或鉴权失败）；也可被用作绕过 path 策略的参数。
- **修复**：`ParsedDestination` 增加 `query`，转发时拼接（并纳入审计/策略）；显式测试 query 透传。

### P2-18 webhook/IM 出站客户端未禁用环境代理与重定向
- **文件**：`platform/services/distributor/webhook.py:34-37`、`platform/services/notifier/channels.py:102-105`
- **描述**：`httpx.AsyncClient(transport=..., timeout=...)` 未设 `trust_env=False`/`follow_redirects=False`（httpx 默认不跟随重定向，但会读 `HTTP(S)_PROXY`）。SSRF 校验针对原 URL 解析后的公网 IP，但实际连接可能经环境代理并经第二次解析，绕过 SSRF（DNS rebinding/代理内网可达）。mcp-gateway 已显式 `trust_env=False`，此处不一致。
- **修复**：统一 `trust_env=False`、`follow_redirects=False`；连接阶段仍建议“解析 IP 直连 + Host/SNI 绑定”。

---

## P3（Cosmetic / 可维护性）

### P3-1 egress-gateway：`sovereignty_profile.armed_profile()` 不读取部署的 endpointSuffixes
- **文件**：`platform/services/egressgateway/config.py:89-90`
- **描述**：`default_profile(mode)` 使用硬编码 `.corp.internal`，忽略 `TIDAL_SOVEREIGNTY_MODEL_ENDPOINT_SUFFIXES`（部署含 `.svc.cluster.local`）。`_is_internal`/airgap 判定与实际集群后缀不一致，可能误判内部目标。

### P3-2 egress-gateway：SNI allowlist 实际不可执行
- **文件**：`platform/services/egressgateway/proxy.py:310-315`、`platform/services/egressgateway/policy.py:153-171`
- **描述**：代理不终结 TLS，`sni` 直接取 CONNECT host 并断言 `sni == host`，`sni_patterns` 与 fqdn 检查等价且无法约束隧道内真实 SNI。需在文档中明确该限制，或改由 L4/L7 感知方案。

### P3-3 egress-gateway：明文 HTTP 响应大小无上限
- **文件**：`platform/services/egressgateway/proxy.py:397-404`
- **描述**：只对请求体设上限；响应逐块回写无累计限制，恶意/异常上游可无限流式回传占用带宽/客户端内存。

### P3-4 egress-gateway：审计链启动只校验最后一行
- **文件**：`platform/services/egressgateway/audit.py:82-102`
- **描述**：`_load_tail` 只校验末条 hash/prev_hash，中间被篡改/截断在启动时不发现；`verify()` 存在但不在启动调用。建议启动时 `verify()` 全链（链长可控）或抽样。

### P3-5 egress-gateway：path 前缀匹配无边界
- **文件**：`platform/services/egressgateway/policy.py:226-230`
- **描述**：`path.startswith(prefix)` 使 `/api` 命中 `/apix/secret`；应要求 `/= boundary` 或显式通配。

### P3-6 mcp-gateway：`verify_call` 在 `tool_hashes` 缺快照时放行 ACTIVE
- **文件**：`platform/services/mcpgateway/pinning.py:245-255`
- **描述**：`pinned is not None and pinned != active.tool_uid` 才拒绝；若快照缺失（历史数据/手工插入）则任意 ACTIVE 通过。建议缺快照即 `TOOL_SCHEMA_CHANGED`。

### P3-7 model-gateway：stream 中断后仍返回 200 + 错误事件（契约如此），但未设置错误指标/审计
- **文件**：`platform/services/modelgateway/service.py:430-433`
- **描述**：符合 spec，但中断事件无审计/usage 结束原因；建议记录 `stream_interrupted` 原因与 request_id。

### P3-8 distributor：`_locks` 字典无界增长
- **文件**：`platform/services/distributor/executor.py:77-85`
- **描述**：每个 record_id 一个 `asyncio.Lock` 永不回收；长生命周期进程内存随记录数增长。建议用带 TTL 的弱引用或按记录状态清理。

### P3-9 distributor：`ready()` 恒为 True
- **文件**：`platform/services/distributor/service.py:119-120`、`app.py:63-72`
- **描述**：就绪探针不检查 DB/vault/S3/git host，依赖故障时仍 ready。

### P3-10 notifier：偏好/站内信/死信用内存存储
- **文件**：`platform/services/notifier/main.py:33-34,53`
- **描述**：生产装配用 `MemoryPreferenceStore`/`MemoryInAppStore`/`MemoryDeadLetterQueue`，重启即丢偏好与死信，无法审计失败通知。

### P3-11 notifier：死信保存完整 payload
- **文件**：`platform/services/notifier/dispatcher.py:106-126`
- **描述**：spec 要求死信只保留安全字段；当前 `dict(payload)` 原样入队。虽然上游调用方已投影，但 `/internal/v1/notify` 可传任意 payload，建议死信层再做白名单投影。

### P3-12 distributor：LocalGitHost 将任务产物 patch 直接 `git apply` 到宿主机工作区
- **文件**：`platform/services/distributor/gitlocal.py:156-213`
- **描述**：未对 patch 的路径做白名单（实测 git 会拒绝 `.git/` 路径，故未构成 RCE），但仍可写入任意工作区路径/创建符号链接。代码跑在含 vault 主密钥的控制面进程，建议对 patch 目标路径加 allowlist（仅 `+++ b/**` 且禁止 `..`/绝对路径/符号链接）作为纵深防御。

---

## 已核对且未见异常的要点（正向确认）

- **SSE 首字节后不重试**：`open_stream` 仅在状态头阶段重试，首块在 `_relay` 消费；`stream_abort` 只发一条 `stream_interrupted` 事件，不拼接第二端点（`service.py:408-445`）。
- **Redis Lua 令牌桶原子性**：`HSET/PEXPIRE` 在脚本内、时间来自 `redis.time()`，多副本不超发（`ratelimit.py:16-43`、`mcpgateway/ratelimit.py:11-38`）。
- **vault 三重绑定 fail-closed**：`use()` 依次校验 credential.owner / task window owner / 调用方 owner / host 白名单 / active / 窗口内，拒绝在解密前；跨用户错乱写审计+告警（`vault.py:336-435`）。
- **明文清零与异常吊销**：`_use_scope` 的 `finally: zero_buffer`、非平台异常 `auto_revoke`、解密失败吊销均正确（`vault.py:147-175,437-447`）。
- **绝不 force-push**：两条 git 路径的请求体均无 `force` 字段；非快进以 409/conflict 处理并回退 MR（changeset 路径成功路径也强制建 MR，符合 Q4 MR-only）。
- **owner 来源不可伪造**：legacy 分发与 changeset 均以 `task.owner_uid` 作为凭据查找键；`_require_task` 再校验 plan.owner == task.owner（`changeset.py:554-562`）。
- **服务令牌常量时间比较**：distributor/notifier 均 `hmac.compare_digest`，未配置返回 503（`routes.py:30-48`）。
- **mcp 非流式审计 fail-closed**：`CallAuditor.allowed` 在 `AuditUnavailable` 时抛 `-32603`（`call_audit.py:58-95`）。
- **egress 审计 fail-closed**：`_finalize` 审计异常把 allow 改为 deny（`policy.py:267-278`）；`require_audit_sink` 默认强制。
- **egress RPZ/DNS 双解析**：`resolve_twice` 要求两次解析一致，拒绝 rebinding；元数据/私网/回环/保留地址默认拒绝（`fqdn.py:163-185`、`policy.py:180-197`）。
- **配额/预算 fail-closed**：默认 `budget_fail_mode=closed`、Redis 读失败 → 503 `budget_unavailable`（开发 open 开关除外，见 P2-1）。
- **不记录 prompt 原文**：`log_prompts` 默认 false；usage 记录仅 token 数与 task/tenant（`metering.py:158-176`）。

## 验证说明

- **构建/测试**：本次为只读审计，未运行全量测试；已用仓库 venv 复现 httpx 流式 `.json()` 行为、熔断器状态机、`git apply` 路径限制三项关键疑点。
- **未覆盖**：`platform/tidal/lease.py` 全文（仅核对 ensure_active/_window 的 owner/window 绑定调用点）、PG 适配器实现细节、部署 YAML 与运行期配置组合。
- **不确定项**：P1-5 虚拟密钥是否另有未检索到的 `tvk_` 校验/交换路径（`grep` 未见）；若存在请以实际调用链修正优先级。