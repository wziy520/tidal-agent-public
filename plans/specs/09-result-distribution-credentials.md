# Spec 09：结果分发与用户托管凭据（N-001 / D-017）

> 绑定输入：`01a-domain-contract.md` §13、`00-architecture-brief.md` §12、`QUESTIONS.md` §五（N-001、D-016、D-017、Q-009/010）。
> 实现边界：`platform/tidal/distribution.py`、`tidal/ports.py`（additive）、`tidal/adapters/vault.py`、
> `services/distributor/**`、`services/notifier/**`。apiserver 的对外 API 与调度器/runner 的调用点由各自负责人接入。
> 本 Spec 先行于实现，作为安全设计依据与验收清单；任何偏离必须记录 QUESTIONS.md。

## 1. 目标与范围

夜间数万个 Agent 任务完成后，平台需要把结果安全地交还给用户：代码类任务用**用户托管的 Git 凭据**把变更推送到用户仓库；
文件类任务把产物同步到用户空间；通知类事件按 uid 推送给任务 owner。核心矛盾是：**自动化任务必须使用用户凭据，
但凭据绝不能进入租户沙箱、不能跨用户错乱、不能落盘或进入日志**。

本波交付四个用户故事：

- US-023 用户凭据保险箱：注册、吊销、元数据查询；信封加密存储；JIT 短期令牌。
- US-024 分发计划：任务提交时携带不可变分发目标，终态时生成幂等分发记录。
- US-025 服务端代理分发：Git push、文件同步、Webhook 三类目标，全程凭据明文不出 distributor 进程。
- US-026 按 uid 通知：任务生命周期与分发事件按用户偏好路由到 IM/邮件/站内信，失败重试并进入死信。

不在本波范围：结算单 API 的对外路由（D-016，apiserver 负责）、真实 KMS/Vault 与对象存储接入（部署侧）、
Git host 的生产实现（本波以 HTTP host 契约 + `httpx.MockTransport` 假宿主验证时序）。

## 2. 威胁模型与安全不变量

威胁主体包括：恶意租户 A 试图使用租户 B 的凭据；被 AI 生成代码攻破的沙箱试图读取宿主凭据；
被投毒的 Webhook URL 诱导服务端访问内网；日志/审计/异常被外部读取；重放或并发导致重复 push。
对应契约 §13.4 六条不变量，逐条落地为可执行检查与测试：

1. **owner 来源不可伪造**：凭据查找键只取不可变任务记录 `task.owner_uid`，绝不取请求体、Header、
   分发记录中的声明。执行器先加载 Task，再以 `task.owner_uid` 调 vault；分发记录 `owner_uid`
   与任务记录不一致时直接失败（fail-closed），不进入解密。
2. **三重绑定 fail-closed**：`credential.owner_uid == 调用方 owner_uid == task.owner_uid`，
   且 `status == active`、host 在注册白名单内、`now` 位于任务窗口。任一条件不满足即拒绝，
   写哈希链审计并发出告警；不向调用方泄露具体失败原因。
3. **明文不出进程**：密文只在保险箱存储；`use()` 内 JIT 解密，yield 可变缓冲区，退出时按字节清零；
   明文不落盘、不写日志、不进审计 payload、不进沙箱、不发往任意网络目标；对外只有短 TTL 的 JIT 令牌。
   唯一受控例外是 JIT 签发：RFC 8693 token exchange / GitLab project token 协议要求把 subject_token
   提交给凭据 host 对应的受信 IdP（TLS），目标是注册白名单内的 host，明文仍不进入日志/审计/持久化。
4. **绝不 force-push**：Git push 代理只发送 `base_sha + patch`，服务端判定非快进返回 409；
   任一目标 `create_mr=true` 时改走「新建源分支 + MR」，记录 `conflict_mr`。请求体中不存在 `force` 字段。
   push 前校验 `repo/branch ∈ credential.scope`，越权在接触宿主前失败。
5. **全量审计 + 窗外吊销**：注册、吊销、每次 use 允许/拒绝、JIT 签发、分发计划与每次状态迁移、
   自动吊销均追加哈希链审计（复用 `tidal.audit`）。任务窗口外使用 → 自动吊销凭据并告警。
6. **入口白名单**：凭据注册 host 必须命中统一仓库/部门自建 host 注册表；Webhook URL 必须命中
   白名单并拒绝私网/回环/链路本地/元数据地址（SSRF），失败关闭。

### 2.1 关键攻击路径推演

- **跨用户凭据错乱**：攻击者控制任务 A，但伪造分发记录或请求参数指向用户 B 的 credential_id。
  保险箱不以请求声明的 owner 查找凭据，而是先读任务 A 的不可变 owner_uid，再要求
  credential.owner_uid 与之一致；三重绑定任一不等即拒绝，且拒绝发生在解密之前，攻击者无法获得
  任何密文或长度侧信道之外的信息。拒绝事件写入审计并递增告警计数，便于安全运营发现批量探测。
- **沙箱内窃取**：任务容器内没有任何用户凭据，只有平台签发的任务令牌；git push 与文件同步由
  distributor 在控制面完成，沙箱即使被完全攻破也只能调用受限的网关接口。JIT 令牌只授予
  repo/branch 最小 scope、TTL 不超过任务窗口剩余时间，任务结束由分销器统一吊销。
- **日志与异常泄露**：Credential 的密文字段设置 repr=False；审计与错误只记录 id/host/purpose；
  上游 HTTP 错误只保留状态码；业务异常在 use() 退出时触发自动吊销。测试会用固定秘密串扫描
  caplog、审计 payload、分发记录 error 字段，确保秘密一次也不出现。
- **重放与并发**：分发记录 id 由任务与目标确定性生成，重复触发返回同一记录；执行器按记录加锁，
  delivering 状态拒绝并发第二次执行，delivered/conflict_mr 直接幂等返回。Git push 携带 base_sha，
  宿主以 compare-and-swap 语义拒绝旧基线，天然抵御并发覆盖写。
- **SSRF 与内网探测**：Webhook 与 IM 渠道共用 SSRF 校验器，DNS 解析结果必须全部为公网地址；
  允许的端口仅 80/443（可配置），禁止 userinfo、fragment 与非 http(s) scheme。即使白名单域名
  被解析到内网地址，也会在连接前被拒绝。测试注入假解析器覆盖回环、私网、链路本地与云元数据地址。
- **供应链与宿主配置**：host 注册表支持精确域名与后缀（如 `.corp.example.com`）两种条目；
  生产配置要求 require_allowlist=true，未列出域名一律拒绝注册。注册成功后 host 与 scope 进入
  AAD，后续修改 host 无法复用旧密文。

## 3. 域模型与状态机

`tidal/distribution.py` 新增全部 frozen 模型：`Credential`、`DistributionTarget`、
`DistributionRecord`、`NotificationPreference`、`SettlementRecord`，以及枚举
`CredentialPurpose`、`DistributionState`、`SettlementState`。模型只做纯校验与纯迁移，不依赖 I/O：

- `CredentialPurpose`：`git_push`、`git_clone`、`mcp`、`file_sync`、`webhook`。
- `Credential`：密文字段 `ciphertext`/`dek_wrapped` 标记 `repr=False`，防止对象被日志打印时泄露；
  `metadata_only()` 返回不含密文的副本，`vault.list()` 只返回该副本。
- `DistributionTarget` 提交时校验形状：git 需要 host/repo/branch；file_sync 需要安全的相对
  `path_prefix`（拒绝 `..`、绝对路径、反斜杠）；webhook 需要 http(s) URL 且不允许 userinfo/fragment；
  `console` 无需外部目标。`Task.params.distribution` 由 `distribution_targets_from_params()` 解析。
- `DistributionRecord` 状态机：`pending → distributing → delivered | failed | conflict_mr`，
  `failed → distributing` 重试，最多 3 次（第 4 次进入拒绝）。`delivered/conflict_mr` 必须有
  `result_ref`；`failed` 必须有 `error`。每次迁移更新 `updated_at`，attempts 只在进入 distributing 时递增。
- `SettlementRecord` 状态机：`pending → confirmed → settled`；`pending/confirmed → disputed → confirmed`
  复核；`settled` 为终态。`confirmed_by`/`settled_at` 由迁移产生。
- `NotificationPreference`：`channels ⊆ {im,email,inapp}`，`events` 支持 `fnmatch` 通配（空表示全部）；
  选择 im 必须配置 `im_webhook`，选择 email 必须配置 `email`。

状态迁移表以 `DISTRIBUTION_TRANSITIONS`/`SETTLEMENT_TRANSITIONS` 常量导出，非法迁移统一抛
`tidal.errors.InvalidTransition`。端口 `CredentialVault/Distributor/Notifier/SettlementRepo` 以
additive 方式加入 `tidal/ports.py`，服务只依赖协议。

## 4. 凭据生命周期与信封加密

**注册**：调用方（apiserver 代理用户）提交 purpose/host/scope/secret/ttl。保险箱依次执行：
owner 非空 → purpose 合法 → host 规范化（小写、去尾点、拒绝 scheme/路径/userinfo）→ 命中 host 注册表
→ purpose 必需的 scope 键（git_push 需 repo+branch；git_clone 需 repo；file_sync 需 path_prefix）
→ 明文非空且 ≤64 KiB → TTL 在 (0, 90 天] 内。通过后生成 `credential_id`，以
`aad = credential_id|owner_uid|purpose|host` 派生上下文，向 KMS 申请每凭据 DEK，
用 AES-256-GCM 加密明文得到 `ciphertext = version|nonce|ct`，再用 KMS 主密钥包裹 DEK 得到
`dek_wrapped`。**AAD 绑定四元组**：交换两条凭据的密文或跨 host 使用会解密失败。
保存后写审计 `credential.register`；审计失败则把凭据置为 revoked 并抛错，保证不出现「有凭据无审计」。

**查询**：`list(owner_uid)` 只返回本人元数据，按创建时间倒序，`ciphertext/dek_wrapped` 为空字节。

**吊销**：仅 owner 或 platform-admin。非授权者得到 `ForbiddenError` 并写拒绝审计；重复吊销幂等；
不存在的 id 返回 `NotFound`。吊销不删除记录，保留审计可追溯性。

**过期**：`expires_at <= now` 时 `use()` 先把状态迁移为 `expired`，写审计并拒绝。过期不是自动吊销，
便于区分自然到期与安全事件。

**KMS 抽象**：`KMS` 协议提供 `generate_data_key(aad)`、`unwrap_data_key(wrapped, aad)`；
`LocalKMS` 为开发态实现，主密钥来自 `TIDAL_VAULT_MASTER_KEY_REF`（base64，32 字节），
每次生成随机 DEK，包裹格式 `version|nonce|ct`，篡改任一字节导致 `InvalidTag`。
生产态替换为云 KMS/Vault 适配器，接口不变。

**使用（三重绑定）**：`use(cred_id, task_id=..., owner_uid=...)` 返回异步上下文管理器。进入时按序校验：
凭据存在 → `credential.owner_uid == owner_uid` → 任务窗口查询结果非空 → `task.owner_uid == owner_uid
== credential.owner_uid` → host 白名单 → active → 未过期 → `now ∈ [window.starts_at, window.closes_at]`。
任一不符：拒绝 + 告警 + 审计（跨用户错乱绝不进入解密）。窗口外额外执行**自动吊销**。
解密失败（密文被篡改/AAD 不符）同样自动吊销。成功时写 `credential.use` 审计（不含明文）、更新
`last_used_at`，yield 可变 `bytearray`；退出时（无论正常或异常）覆盖清零。使用过程中若发生**非平台域异常**（编程错误、未知异常），
视为凭据可能已泄露到调用栈，自动吊销并写 `credential.auto_revoke(reason=use_failed)`；
`UpstreamError` 等平台域可重试错误（例如 Git 宿主临时 5xx）不吊销凭据，避免攻击者用
一次网络抖动制造拒绝服务，重试语义因此保持有效。

**任务窗口**：`TaskWindow(task_id, owner_uid, starts_at, closes_at)`。`window_from_task(task, grace_s)`：
起点为 `started_at or created_at`；终点为 `finished_at + distribution_grace`（默认 3600s），否则
`deadline + grace`，都没有则为 None（长任务开放窗口）。分发发生在任务终态之后，因此宽限期属于
「任务窗口」的一部分，Spec 明确该定义以避免分发被误判为窗外使用。窗口外使用仍触发吊销。

**JIT 令牌**：`mint_jit_token(cred_id, task_id, scope, ttl_s)` 复用同一套绑定校验，并额外校验
`scope` 是凭据 scope 的**子集**（递归比较 dict/list，防止权限放大）。TTL 取
`min(请求 TTL, 任务窗口剩余时间, 凭据剩余有效期, JIT 上限)`，保证「TTL ≤ 任务时长」。
明文解密后交给注入的 `JitTokenMinter`（RFC 8693 token exchange 或 GitLab project token），
返回的令牌只登记在内存中以供任务结束时吊销；审计只记录 cred_id/task/host/ttl，绝不记录令牌。
`revoke_jit_tokens(task_id)` 在分发结束的 finally 中调用，逐个调用 minter 的 revoke，失败不阻断主流程。

## 5. 分发计划与状态迁移

`DistributionPlanner.plan(task)`：

1. 若该任务已有分发记录，直接返回（计划幂等）。
2. 解析 `task.params.distribution`；缺省返回空列表；超过 10 个目标拒绝。
3. 以 `task.owner_uid` 查询本人凭据元数据（不读请求声明），逐个目标校验：
   git_push 需 active 的 GIT_PUSH 凭据且 host 匹配、repo 相等、branch 匹配 scope（支持 `*` 通配）；
   webhook 需 WEBHOOK 凭据且 host 等于 URL hostname，URL path 命中 scope 前缀；
   file_sync 需 FILE_SYNC 凭据，且目标前缀位于凭据授权前缀之下；console 无需凭据。
4. 任一目标不合法则整单拒绝（400），不产生部分记录。
5. 记录 id 由 `sha256(task_id|index|canonical(target))[:32]` 生成，重复执行得到相同 id；
   `created_at = updated_at = now`，状态 pending。保存后写 `distribution.planned` 审计。

`DistributionRecord` 的并发控制：执行器按 record_id 加进程内异步锁；`delivered/conflict_mr` 幂等返回；
`distributing` 返回 409；`failed` 且 attempts ≥ 3 返回 409，否则允许一次重试。attempts 在进入
distributing 时由域模型递增。

## 6. Git push 代理时序（进程内，凭据不出进程）

distributor 进程内执行，沙箱只持有任务令牌：

1. 从任务记录取 `result_uri`，经 `ResultSource` 读取 patch/bundle 字节；缺失即失败。
2. 选择 owner 的 active GIT_PUSH 凭据，凭据 host 必须等于目标 host。
3. **先用凭据元数据校验** `target.repo` 与 `target.branch` 在 scope 内；越权在任何网络调用前失败。
4. 进入 `vault.use()`，取得明文（bytearray）。以 Bearer 方式调用 Git host 适配器：
   `GET /repos/{repo}/branches/{branch}` 取 `head_sha`（404 表示新分支，base 为空）；
   `POST /repos/{repo}/pushes`，body 含 `branch/base_sha/patch_b64`。**body 永不含 force 字段**。
5. 200 返回 `commit_sha` → 记录 `delivered`，result_ref=commit_sha。
6. 409（非快进）→ 若 `create_mr=true`：`POST /repos/{repo}/merge_requests`，source 为
   `tidal/<task_id[:8]>`，target 为目标分支，携带同一 patch，返回 `web_url` → 记录 `conflict_mr`，
   result_ref=MR URL。若 `create_mr=false` → 记录 failed，错误为「non-fast-forward」。
7. 退出 use() 前明文清零；非平台域异常触发自动吊销，平台域可重试错误按失败记录重试；
   任一失败都由执行器把记录置 failed，错误文本经过脱敏（不上抛上游响应体、不包含凭据）。

生产 Git host 适配器可替换为「临时工作区 git fetch→apply→push」，但对上层暴露同样的
fetch/head/push/MR 语义；禁止调用 `git push --force`，代码审查与测试双重约束。

## 7. 文件同步时序

- 目标 `path_prefix` 必须是安全相对路径；最终对象键固定为
  `tenants/{tenant_id}/users/{owner_uid}/{path_prefix}/{task_id}.bin`。
- `MemoryFileStore` 与未来对象存储适配器都必须在拼键前重新校验 tenant/owner/prefix 段，
  任何 `..`、绝对路径、空段、非法字符都拒绝；由此保证租户前缀不可逃逸。
- 若目标声明 host，则使用 owner 的 FILE_SYNC 凭据（同样三重绑定）；否则平台内部存储直接写入。
- 结果 URI 写入 `result_ref`，状态 delivered。文件同步同样先读 `result_uri`，缺失即 failed。

## 8. Webhook 与 SSRF 防护

- 复用 `services/mcpgateway.ssrf.SsrfValidator`：解析 URL（仅 http/https、禁止 userinfo/fragment）、
  解析 DNS、拒绝非公网地址（除非显式配置内部 CIDR）、端口白名单；`require_allowlist=true` 时
  host 必须命中 `TIDAL_DISTRIBUTOR_WEBHOOK_ALLOWLIST`。
- 失败抛 `BlockedDestination`（TidalError 子类），执行器记录 failed，不重试 SSRF 失败以外的临时错误？
  当前策略：所有失败均按分发状态机重试（≤3），但 SSRF 校验在每次重试前重新执行。
- 成功后以 JSON 发送 `{event, payload}`；owner 的 WEBHOOK 凭据用于 HMAC-SHA256 签名
  （`X-Tidal-Signature: sha256=...`），签名密钥同样只在 use() 内可见。
- payload 只包含 task_id/distribution_id/kind/state/result_ref，绝不包含 task.params（可能含密钥）。

## 9. 通知服务

`Notifier.notify(uid, event, payload)`：

1. 读取 uid 的 `NotificationPreference`；无配置时默认仅 inapp、订阅全部事件。
2. 事件过滤：`events` 非空时按 fnmatch 匹配，不匹配则静默忽略。
3. 按 channels 顺序逐个渠道发送；每渠道最多 3 次，指数退避（可注入 sleep 便于测试）。
4. 单渠道最终失败 → 写死信（uid/event/channel/attempts/error/ts，payload 只保留安全字段），
   继续尝试其他渠道；通知失败绝不影响任务与分发结果。
5. 渠道：`inapp` 写站内信存储；`im` POST 到用户配置的 webhook（同样过 SSRF 白名单）；
   `email` 通过可注入 `EmailSender` 发送（生产为 SMTP，测试为 fake）。
6. 对外内部入口 `POST /internal/v1/notify` 使用服务令牌；健康检查/指标同其他服务。

分发执行器在 delivered/failed/conflict_mr 迁移后调用 notifier；通知器构造 payload 时只从任务/记录
的安全字段投影，禁止透传 `task.params`。任务生命周期事件（提交/开始/成功/失败/取消）由 apiserver/
scheduler 通过同一 Notifier 接口触发，本波提供 `notify_task_event()` 供接入。

## 10. 审计链

所有安全相关动作写 `AuditEntry` 并交给 `AuditRepo.append()`（内存/PG 实现负责
`hash = sha256(prev_hash|canonical(content))`）。动作命名：`credential.register`、`credential.revoke`、
`credential.use`、`credential.denied`、`credential.jit_mint`、`credential.auto_revoke`、
`distribution.planned`、`distribution.started`、`distribution.delivered`、`distribution.failed`、
`distribution.conflict_mr`。payload 白名单：cred_id/task_id/owner_uid/purpose/host/reason/state/
result_ref；永不写明文、密文、JIT 令牌、完整 URL query。审计失败时凭据访问 fail-closed。

## 11. API、配置与指标

内部 API（服务令牌 `Authorization: Bearer <TIDAL_DISTRIBUTOR_SERVICE_TOKEN>`，常量时间比较；
未配置令牌时返回 503）：

- `POST /internal/v1/distribute/{task_id}`：任务必须终态；幂等 plan+execute；返回记录列表信封。
- `POST /internal/v1/distributions/{record_id}/retry`：owner 服务侧重试入口（≤3 次）。
- notifier：`POST /internal/v1/notify`，body `{uid,event,payload}`。
- 每服务 `/healthz`、`/readyz`、`/metrics`。

关键配置（环境变量）：`TIDAL_DISTRIBUTOR_SERVICE_TOKEN`、`_GIT_HOST_ALLOWLIST`、
`_WEBHOOK_ALLOWLIST`、`_ALLOW_HTTP`、`_DISTRIBUTION_GRACE_S`、`_MAX_TARGETS`；
`TIDAL_VAULT_MASTER_KEY_REF`；`TIDAL_NOTIFIER_SERVICE_TOKEN`、`_MAX_ATTEMPTS`、`_RETRY_BACKOFF_MS`、
`_SMTP_*`、`_IM_WEBHOOK_ALLOWLIST`。所有 secret 字段 `repr=False`。

指标：`distributions_total{kind,state}`、`distribution_attempts_total{kind}`、
`credential_use_total{outcome}`、`credential_binding_violations_total`、`credential_auto_revoke_total`、
`notifications_total{event,channel,outcome}`、`notification_deadletter_total{channel}`。
告警只带 label 与 cred_id 前缀，不带凭据内容。

## 12. TDD 任务卡

| # | 任务卡 | RED 测试要点 | GREEN 验收 |
|---|---|---|---|
| T1 | 域模型与状态机 | frozen；非法迁移；attempts 上限；delivered 必须 result_ref；结算迁移；目标形状/路径遍历 | `tidal/distribution.py`，单测 ≥95% |
| T2 | KMS 与信封加密 | DEK 包裹/解包；AAD 交换失败；密文篡改 | `LocalKMS` + `envelope_encrypt/decrypt` |
| T3 | 注册/查询/吊销 | host 白名单；scope 必填键；元数据无密文；越权吊销 403；审计链 | `Vault.register/list/revoke` |
| T4 | use 三重绑定 | 跨用户/跨任务/缺任务/revoked/expired/窗外/host 阻断；清零；异常吊销；审计失败 fail-closed | `_UseScope` + 自动吊销 |
| T5 | JIT 令牌 | scope 子集；TTL 上限；任务结束吊销；令牌不入审计 | `mint_jit_token` + minter 注入 |
| T6 | 分发计划 | 幂等 id；owner 取自任务；无凭据拒绝；git/file scope 校验 | `DistributionPlanner` |
| T7 | Git push 代理 | 成功；409 → MR；无 force；scope 越权零网络调用；错误脱敏 | `GitPushProxy` + `HttpGitHost`（MockTransport） |
| T8 | 文件同步 | 租户前缀；路径遍历拒绝；成功 URI | `FileSyncExecutor` |
| T9 | Webhook | 白名单/私网阻断；HMAC 签名；payload 无 params | `WebhookSender` |
| T10 | 执行器 | 幂等；重试≤3；record/task owner 不一致失败；通知不回滚结果；审计链 | `DistributionExecutor` |
| T11 | 内部 API | 令牌缺失/错误 401/503；非终态 409；信封；健康/指标 | `services/distributor/routes.py` |
| T12 | 通知服务 | 偏好路由；事件过滤；重试；死信；SSRF；payload 脱敏 | `services/notifier/**` |

## 13. 验收标准与遗留

验收：新模块单测覆盖率 ≥85%；§13.4 六条不变量均有对应测试（跨用户拒绝、明文不入日志/审计、
窗外吊销、MR 回退且无 force、scope 校验、审计链可验证）；全仓既有测试不回归；ruff 全绿。

已知遗留（不阻塞本波）：
1. 凭据存储当前为内存适配器，生产需接加密 PG/Vault；`KMS` 接口已就绪。
2. 对外 `/api/v1/credentials`、`/api/v1/tasks/{id}/distributions`、通知偏好 API 由 apiserver 负责人挂载。
3. Git host 生产适配器（真实 git 二进制或 GitLab API）与真实 SSRF DNS 解析需集成环境验证。
4. 结算单服务端生成/迁移（D-016）本波仅交付模型与状态机，仓储实现由后续波次完成。
5. 服务间触发（scheduler/runner 在任务终态调用 distribute）由调用方接入，本波交付幂等内部端点。