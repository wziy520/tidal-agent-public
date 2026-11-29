# TidalAgent 域核心 `platform/tidal/` 逻辑审计

> 审计范围：`platform/tidal/**`（models/statemachine/calendar/fairshare/headroom/workflow/tenancy/policy/lease/distribution/selfservice/ports/errors/config/audit/principal/org/quota_tree/scheduling_policy/changeset/merkle/sovereignty/adapters{memory,memory_org,pg,pg_*,redisx,s3,vault*,kms}）
> 基准：`plans/specs/01a-domain-contract.md`、`13-workflow-framework.md`、`14-product-decisions.md`
> 方法：逐文件追踪真实调用路径，结合 `platform/services/**` 与 `platform/tests/**` 交叉验证触发条件。只列可触发的逻辑异常，不含纯风格问题。
> 日期：2026-11-23

## 统计

| 级别 | 数量 | 含义 |
|---|---:|---|
| P0 | 3 | 阻断/安全/数据丢失/正确性致命 |
| P1 | 6 | 功能 bug / 安全缺口 |
| P2 | 18 | 边界、并发、语义偏差、次要不变量 |
| P3 | 10 | 低风险/防御性/cosmetic |
| **合计** | **37** | |

**总体结论：REQUEST CHANGES**。P0-1（租约吊销可被并发续租复活）与 P0-2/P0-3（治理/ABAC 字段落库即丢失）必须先修。

---

## P0（必须阻断合入）

### P0-1 租约 CAS 只比较 `renew_count`，并发续租可把 REVOKED/EXPIRED 租约复活
- **位置**：`platform/tidal/adapters/pg_lease.py:157-170`（`PgLeaseRepo.save`），配合 `platform/tidal/lease.py:769-804`（`renew`）、`platform/tidal/lease.py:891-907`（`revoke`）
- **异常**：`save` 的 WHERE 是 `lease_id = :id AND renew_count <= :new_count`，而 `_values()` 会同时写回 `status / revoked_at / revoke_reason`。吊销不改变 `renew_count`，因此一个已读取旧租约的续租请求只要在吊销后落库，就能通过 `renew_count` 比较，把 `status=REVOKED` 覆盖为 `RENEWED` 并清空 `revoked_at/revoke_reason`。
- **触发**：runner 读到 active 租约（renew_count=0）→ 安全管理员 `revoke` 落库（REVOKED，count=0）→ runner 的 `renew` 落库（`where 0 <= 1` 成立）→ 租约恢复可用。多副本下 `LeaseService._lock`（进程内）完全无效。同理 `validate()` 写入 EXPIRED 后也可被旧续租覆盖。
- **修复**：续租使用严格 CAS：`WHERE lease_id=:id AND status IN ('active','renewed') AND renew_count = :expected_renew_count`，并以 `renew_count+1` 写回；吊销/过期用独立 SQL（不参与 renew 的 CAS）。或用 `SELECT ... FOR UPDATE` 在同一事务内读改写。补充“吊销与续租并发”的集成测试（两个真实会话）。

### P0-2 Tenant 治理/配额字段在 PG 往返中静默丢失，层级配额被绕过
- **位置**：`platform/tidal/adapters/pg_convert.py:84-113`（`tenant_to_values` / `tenant_from_mapping`）、`platform/tidal/adapters/pg_schema.py:46-71`（`TenantRow`）
- **异常**：`Tenant` 的 `org_unit_id/bu/data_domain/sovereignty_profile` 以及 `TenantQuota.storage_gb/mcp_calls_per_day/egress_gb` 既不在 `TenantRow` 列中，也不在 converter 中。`tenant_service.create_tenant` 明确写入 `org_unit_id/bu/data_domain`（`platform/services/apiserver/services/tenant_service.py:145-158`），但任何 `get/list/by_owner` 返回后这些字段一律为 `None/0`。
- **触发/后果**：重新加载的 org_unit 租户 `org_unit_id=None` → `QuotaGate.check_tenant` 直接 `return None`（`platform/services/policy/quota_gate.py:84-85`），跳过整棵祖先配额；`exclusions()` 也跳过该租户；`authz_dep` 的 `owner_bu=None`；调度策略 `bu_weights`/band 匹配失效。属于静默数据丢失 + 配额/ABAC 绕过。
- **修复**：扩展 `tenants` 表与 Alembic migration（含 `org_unit_id/bu/data_domain/sovereignty_profile` 与配额扩展列），在 `tenant_to_values/tenant_from_mapping` 中完整映射，并加 PG round-trip 测试断言这些字段。

### P0-3 Task 的 ABAC 字段（org_unit_id/project_id/data_level/zone）落库即丢失
- **位置**：`platform/tidal/adapters/pg_convert.py:19-46`（`TASK_FIELDS`）、`:56-67`（转换器）、`platform/tidal/adapters/pg_schema.py:74-160`（`TaskRow` 无对应列）
- **异常**：`Task` 模型含 `org_unit_id/project_id/data_level/zone`，提交路径设置 `org_unit_id=tenant.org_unit_id`（`task_submit.py:361`），但 `TASK_FIELDS` 不含这四个字段、表也无列。读取后 `org_unit_id=None`、`data_level=L2`、`zone=None`。
- **触发/后果**：`usage_from_tasks_async` 以 `task.org_unit_id` 过滤（`quota_gate.py:191`），所有任务被过滤掉 → 层级并发配额永远按 0 计算；调度 `band_for(clearance=task.data_level)` 永远按 L2 匹配；runner `launcher.py:173` 渲染 egress 时取 L2。对 L3/L4 任务构成降级放行。注意提交路径本身也未把 `params.data_level` 写入 `Task.data_level`，两个缺陷叠加。
- **修复**：为 `tasks` 加列并纳入 `TASK_FIELDS`/转换器；提交时从模板/参数解析并写入 `data_level/zone/project_id`；增加“提交 L3 → 重载 → 调度/egress 仍为 L3”的集成测试。

---

## P1（合入前必须修复）

### P1-1 审批 TTL 未被 `requested_ttl_s` 约束，短时审批可换长时租约
- **位置**：`platform/tidal/lease.py:520-546`（`ApprovalService.require`）、`:640-657`（`_effective_ttl`）、`:659-735`（`issue`）
- **异常**：`require` 只用 `ttl_s` 对比 `policy.max_ttl_s`，从未校验 `ttl_s <= approval.requested_ttl_s`。用户申请 60s 审批，`issue` 可申请窗口允许的 3600s，租约仍使用该审批。
- **触发**：`request(ttl_s=60)` → 审批通过 → `issue(ttl_s=3600)`，`require` 返回 60s 的审批，`_effective_ttl` 按窗口/KMS 上限给出 3600。
- **修复**：`require` 拒绝 `ttl_s > min(approval.requested_ttl_s, policy.max_ttl_s)`，或在 `issue` 把 effective ttl 再与 `approval.requested_ttl_s` 取 min；单测覆盖 60s 审批申请 3600s 被拒。

### P1-2 Clearance 的 `scope` 被忽略，任一域的高密级授权被放大为全局授权
- **位置**：`platform/tidal/principal.py:76-82`（`_effective_clearance`）
- **异常**：`Clearance` 明确带 `scope`（`org.py:207-232`），但 `build_principal` 对全部 active clearance 取 `max(level.rank)`，`PrincipalAttributes` 只保留单一 `clearance`。PDP 直接 `subject.has_clearance(resource.data_level)`（`services/policy/pdp.py:113`），不检查资源所属 domain/scope。
- **触发**：用户仅持有 `scope="project-A"` 的 L4 clearance，即可对任意 L4 任务通过硬性密级检查（其余 project/BU 条件另算）。
- **修复**：Principal 保存分域 clearance 映射（scope→max level），PDP 按 `resource.project/data_domain` 解析；或在 `build_principal` 只取与请求资源 scope 匹配的 clearance（需把 scope 传入）。

### P1-3 无 Membership 的用户被判定为 `active`（fail-open）
- **位置**：`platform/tidal/principal.py:97-110`（`_status_from_membership`）
- **异常**：`membership is None` 时返回 `"active"`。`authz_dep.resolve_subject` 在目录可用但 `by_uid` 未命中时正是传 `membership=None`。
- **触发**：已离职/未入职（无 membership 行）的 uid 仍可构建 active principal；PDP 仅对 terminated/suspended 做硬拒绝（`pdp.py:107-112`），因此该用户可通过 PEP 进入后续检查。
- **修复**：无 active membership 时默认 `suspended`（或直接抛出拒绝），仅显式开发身份可覆盖；单测覆盖“目录无记录 → 拒绝”。

### P1-4 `ensure_active` 遇到 EXPIRED 租约或续租次数耗尽后永久拒绝，凭据在任务中途失效
- **位置**：`platform/tidal/lease.py:856-889`（`ensure_active`）、`:769-804`（`renew`）、`:104-105`（renew limit）
- **异常**：`by_task` 返回该任务的全部租约（含 EXPIRED）。`ensure_active` 对匹配项直接 `validate`，过期即抛 `ForbiddenError`，不会走 `issue` 新建；而 `sweep_expired` 只改状态不删除行。续租达到 `max_renews` 后 `renew` 抛 `ValidationError`，`ensure_active` 也没有“新建租约”兜底。
- **触发**：长任务使用凭据 1h 后租约到期（或 3 次续租后），此后每次 `Vault.use` 都失败直到任务结束。
- **修复**：`ensure_active` 跳过/忽略 REVOKED/EXPIRED 租约并调用 `issue`（REVOKED 仍应拒绝，EXPIRED 可重发）；续租额度耗尽时也走重新签发（受审批约束）。补“跨过租约到期后继续使用”的用例。

### P1-5 `tenants.kind` 约束不允许 `org_unit`，API 允许的租户创建在 PG 上必失败
- **位置**：`platform/tidal/adapters/pg_schema.py:49`（`kind IN ('employee','team')`） vs `platform/services/apiserver/schemas/tenants.py:41`（`Literal["employee","team","org_unit"]`）与 `models.py:189`
- **异常**：`TenantCreate.kind` 与 `Tenant.kind` 都接受 `org_unit`，但表级 CHECK 拒绝，`PgTenantRepo.save` 抛 `IntegrityError`（未转换为 Conflict），接口 500。
- **修复**：CHECK 增加 `org_unit`，同步 Alembic migration；增加 org_unit 租户创建用例。

### P1-6 吊销 Credential 不级联吊销已签发 Lease / JIT token
- **位置**：`platform/tidal/adapters/vault_admin.py:120-143`（`revoke`）
- **异常**：只把 credential 状态置 `revoked`，不调用 `LeaseService.revoke_prefix`/按 credential 吊销，也不处理 `Vault._jit_tokens`。已签发的 JIT token 在 TTL 内仍可直接用于 MCP/git；已签发 lease 若 `LeaseService` 未配置 `credential_lookup`（该参数可选，`lease.py:820-827` 直接放行）仍可续租。
- **触发**：用户发现凭据泄露 → `DELETE /credentials/{id}` → 已发出的 git/MCP token 继续有效最长 1h。
- **修复**：`revoke` 内按 credential 吊销租约（新增 `LeaseRepo.revoke_by_credential`）并撤销该 credential 关联的 JIT token；生产装配强制 `credential_lookup`。补泄露响应用例。

---

## P2（应修，边界/并发/语义偏差）

### P2-1 PG dequeue 的“每租户队首”无 ORDER BY，租户数 > limit 时公平性依赖数据库任意顺序
- **位置**：`platform/tidal/adapters/pg_sql.py:23-54`（`DEQUEUE_HEADS_SQL`）、`platform/tidal/adapters/pg.py:267-293`
- **异常**：`active_tenants → heads` 只为每个租户取 1 条，但对 `heads` 的 `LIMIT` 没有 `ORDER BY`。当活跃租户数超过 `limit`，哪些租户进入本轮候选由 PG 任意决定；DRF 只作用于已取回的候选，未进入本轮的高优先级/饥饿租户无法被公平调度（`DEQUEUE_FILL_SQL` 也只在有空位时按全局优先级补）。
- **修复**：对 `heads` 按 `(priority DESC, queued_at, id)` 或租户轮转键排序后再 LIMIT；或先按租户公平键抽样。补 >limit 租户的公平性测试。

### P2-2 `LeaseService.issue` 缺少 PEP-3 策略检查（仅 `renew` 有）
- **位置**：`platform/tidal/lease.py:659-735` vs `:829-854`
- **异常**：`issue` 校验窗口/owner/credential/审批/吊销标记，但不调用 `_policy_check`。当前主要入口 `Vault.use` 会先做策略检查，但 `LeaseService` 是公开的 domain 服务（API/分发进程可注入），直接 `issue` 会绕过 ABAC credential.use。
- **修复**：把 `_policy_check(lease)` 前移到 `issue`（用构造中的 lease 参数），或新增 `_policy_check_request(credential_id, task_id, owner_uid, host, scope)`，`issue/renew` 共用。

### P2-3 Memory 租约仓库无 CAS，`revoke` 也不取 `_lock`，内存/测试栈同样可被续租复活
- **位置**：`platform/tidal/adapters/vault_lease.py:65-67`（`save`）、`platform/tidal/lease.py:891-907`（`revoke`）
- **异常**：`MemoryLeaseRepo.save` 无条件覆盖；`renew` 有进程内锁，但 `revoke` 没有。异步交错下 `revoke` 与 `renew` 的 `save` 可互相覆盖，测试/内存栈行为与 PG（本应有 CAS）不一致。
- **修复**：内存实现加入与 PG 等价的 `renew_count/status` CAS；`revoke` 与 `renew` 共用同一把 asyncio.Lock。

### P2-4 任务/变更集的乐观锁使用 `updated_at <= excluded.updated_at`，同时间戳并发写会丢更新
- **位置**：`platform/tidal/adapters/pg.py:133-147`、`platform/tidal/adapters/pg_changeset.py:120-137,159-175`、`platform/tidal/adapters/memory.py:69-85`
- **异常**：`<=` 允许两个持有相同 `updated_at` 的写者都成功，后者静默覆盖前者（例如同一注入 `now` 的两个状态迁移，或 `updated_at` 精度不足）。不是“检测到陈旧”，而是“后写覆盖”。
- **修复**：改为严格 `>`（即拒绝 equal）或引入独立 `version` 列做 CAS；内存实现同步。

### P2-5 `default_2026()` 的默认窗口是 20:00-08:00，与契约/配置的 18:00-08:00 不一致
- **位置**：`platform/tidal/calendar.py:29-31`
- **异常**：`_DEFAULT_WINDOW_START = time(20, 0)`；`TidalSettings.weekday_window` 默认 `18:00-08:00`（`config.py:47`），生产 `scheduler/main.py:166` 用 settings，而 `memory_runtime.py:159`、多个测试使用 `default_2026()`，导致本地/内存运行比生产晚 2 小时开窗。
- **修复**：默认常量改为 18:00，或让 `default_2026` 接收 settings 窗口；补一致性测试。

### P2-6 `Hysteresis` 默认阈值与契约/配置漂移（0.35/0.20 vs 0.25/0.15）
- **位置**：`platform/tidal/headroom.py:23-26`
- **异常**：契约 §5 与 `config.py:37-41` 为 `theta_start=0.25, theta_stop=0.15, stop_streak=2`；模块默认 `0.35/0.20` 且额外 `start_streak=3`。直接 `Hysteresis()`（测试与部分装配）与生产 settings 阈值不同。
- **修复**：默认值与配置/契约对齐，start_streak 若为产品决策（D-019 扩展）需写入契约；补默认值断言。

### P2-7 `pg_anchor.append_root` 的幂等分支在“同内容重放”时可能误报冲突，且复用已中止会话
- **位置**：`platform/tidal/adapters/pg_anchor.py:57-83`
- **异常**：`IntegrityError` 后以 `existing == anchor` 判定幂等，但 dataclass 包含 `created_at`；两个副本对同一天生成同 id/root、不同 `now` 的 anchor 时被判为“content 不同”并抛 `AuditIntegrityError`。若调用方传入了 `session`，失败 INSERT 已使事务中止，随后 `self.get(..., session=session)` 会触发 `PendingRollbackError`。
- **修复**：按 `(anchor_id, root, count, start/end_entry_id)` 等内容字段判定幂等；重试读取使用独立新会话/保存点；并发锚定测试。

### P2-8 JIT token 仅登记在进程内存，重启后无法在任务结束/离职时撤销
- **位置**：`platform/tidal/adapters/vault.py:127-128`（`_jit_tokens/_jit_owner`）、`:264-311`
- **异常**：`mint_jit_token` 将 token 记入 `_jit_tokens` 内存字典；`revoke_jit_tokens/revoke_owner` 只能撤销当前进程见过的 token。apiserver 重启后，已签发 token 仍有效至 TTL（最长 1h），无法被主动 revoke。
- **修复**：持久化 token id/credential/task 绑定（Redis/PG），revoke 时按 task/owner 查询并调用 minter；或把 JIT token 本身做成可校验的短期 JWT 并依赖状态黑名单。

### P2-9 `HostPolicy` 默认 `require=False`，默认构造即“任意 host 允许”
- **位置**：`platform/tidal/adapters/vault_crypto.py:92-114`
- **异常**：`Vault.__init__` 默认 `host_policy or HostPolicy()`（`vault.py:115`），空条目 + `require=False` → `is_allowed` 返回 True。生产装配目前都显式传 `require=True`，但任何漏传的装配/测试替身都会放开 host 白名单，与契约 §13.4“注册 host 白名单”相反。
- **修复**：默认 `require=True`（空列表即全拒），显式开发态才允许 permissive；构造参数命名改为 `allow_unlisted`。

### P2-10 `validate_scope` 允许任意额外键原样明文入库；`repos` 通配符未校验
- **位置**：`platform/tidal/adapters/vault_crypto.py:72-89`、`platform/tidal/changeset.py:400-408`
- **异常**：`Credential.scope` 会被明文持久化（只加密 secret 字段）。`validate_scope` 只检查必需键，未拒绝 secret 形态键（如 `token/password`），也未校验 `repos` 列表；`_scope_matches` 会接受 `repos=["*"]`，使凭据匹配任意仓库（`validate_repo` 对 `repo` 禁 `*`，但 `repos` 未走该校验）。
- **修复**：scope 键白名单化并复用 `_reject_secrets`；`repos` 逐项 `validate_repo`；`scope_is_subset` 对 bool/int 做严格类型比较（当前 `True == 1` 为真）。

### P2-11 Task 重试/延期重排不清 `queued_at` 与错误信息，老化/队位沿用首次入队时间
- **位置**：`platform/tidal/models.py:105-139`
- **异常**：`QUEUED` 时仅在 `queued_at is None` 时赋值；`FAILED→QUEUED` / `EXPIRED→QUEUED` 保留旧 `queued_at`，且不清 `error/result_uri`。调度侧 requeue SQL 也只改 state/run_after（`services/scheduler/sql.py:58-72`），重试任务会因“已等待很久”获得不当老化优势，或展示旧错误。
- **修复**：离开终态重新入队时显式重置 `queued_at=now`（是否保留原等待时间需产品确认），重试时清 `error`；调度 requeue 同步更新 `queued_at`。

### P2-12 多个模型缺少 timezone-aware 校验，naive 时间在比较点抛 TypeError
- **位置**：`platform/tidal/models.py:65-98`（Task.created_at/updated_at/deadline）、`platform/tidal/distribution.py:222-236`（DistributionRecord）、`:276-291`（SettlementRecord）、`platform/tidal/selfservice.py:76-79`（PAT.expires_at）
- **异常**：`transition` 才校验 `now`，模型构造本身允许 naive 时间；`scheduler` 用 `task.deadline < now`、PAT 用 `expires_at > now` 时 naive vs aware 直接 TypeError（或静默错误排序）。契约要求所有域时间 aware。
- **修复**：在 `model_validator(mode="after")` 对时间字段统一 `require_aware`；补 naive 输入拒绝测试。

### P2-13 `Clearance.is_active` 忽略 `reviewed_at`，尚未生效的审批被当作有效
- **位置**：`platform/tidal/org.py:227-232`
- **异常**：只判断 `now < expires_at`；`reviewed_at` 在未来（预登记、审核尚未生效）仍返回 active，并进入 `_effective_clearance`。
- **修复**：`reviewed_at <= now < expires_at`。

### P2-14 `check_flow` 对 export-controlled 数据要求目的域必须 Z3，但 `DataClass` 允许其位于 Z2，导致同域流动也被硬拒
- **位置**：`platform/tidal/sovereignty.py:328-341` vs `:196-208`
- **异常**：`DataClass` 允许 `export_controlled=True` 的 L3 位于 Z2；`check_flow` 对 export-controlled 一律 `dst is not Z3 → hard deny`，即使 `src.zone == dst == Z2`，该数据永远无法被任何主体读取/流转。
- **修复**：同域流动先于 export-control 判定，或限制 export-controlled 数据只能位于 Z3；明确产品语义并补测试。

### P2-15 `namespace_spec_for_unit` / `build_principal` 用位置解析 BU/Division/Dept，跳过层级时标签错位
- **位置**：`platform/tidal/tenancy.py:199-211`、`platform/tidal/principal.py:89-94`
- **异常**：两者固定 `parts[1]=bu, parts[2]=division, parts[3]=department`。`ALLOWED_CHILD_KINDS` 允许 GROUP→BG→BU 或 GROUP→BU 等跳跃，路径 `group/bg/bu/...` 下 `parts[1]` 是 BG 而非 BU，导致 namespace 标签、`owner_bu` 与 band/bu_weights 匹配错位。
- **修复**：按祖先链的 `kind` 取值而非路径下标；或要求路径始终补齐层级并在 `validate_org_tree` 强制。

### P2-16 L4 工作流只校验声明的 distribution，不校验步骤类型，可绕过“L4 不导出”
- **位置**：`platform/tidal/workflow.py:347-363`
- **异常**：L4 检查只看 `distribution_kinds/distribution` 是否含 `git_push/file_sync`；若工作流含 `type=git_push` 或 `file_sync` 的步骤、但未声明 distribution，则通过校验，运行时仍可导出。
- **修复**：同时检查 `step.type in {GIT_PUSH, FILE_SYNC}`；补 L4+git_push 步骤用例。

### P2-17 租约签发不校验 `host/scope` 与凭据一致
- **位置**：`platform/tidal/lease.py:659-735`
- **异常**：`issue` 接受调用方传入的 `host/scope`，却不与 `credential.host/credential.scope` 比对（`credential_lookup` 只校验 owner/active）。可签发绑定到其他 host、超出凭据 scope 的租约；`revoke_prefix(host=...)` 也会漏掉错绑租约。
- **修复**：`host` 必须等于 credential.host；`scope_is_subset(scope, credential.scope)` 否则拒绝。

### P2-18 事件分区只预建 3 个月，越界写入直接失败
- **位置**：`platform/tidal/adapters/pg_schema.py:325-344`
- **异常**：`ensure_event_partitions(months_ahead=3)` 只覆盖当前月 +3；任务事件 `ts` 超过范围时 `PgEventSink.publish` 抛 `UpstreamError`，或经 outbox 重放时持续失败。无 default partition。
- **修复**：加入 default partition 或运维定时任务 + 启动告警；写入失败应可重试而非丢事件。

---

## P3（可选/防御性）

### P3-1 FORCE_OPEN/FORCE_CLOSED 下 `next_transition` 返回 8 天后的任意边界
- `platform/tidal/calendar.py:237-254`：`_next_flip` 找不到翻转时返回 `candidates[-1]`；人工 override 下 `is_open` 恒定，调用方会得到无意义的“下次切换”时间。建议 override 时返回 `None` 或明确的 `datetime.max` 语义。

### P3-2 `Hysteresis.update` 对 NaN headroom 不关闭闸门
- `platform/tidal/headroom.py:168-190`：`nan < theta_stop` 与 `nan >= theta_start` 均为 False，已 admittable 状态会保持。`compute_headroom` 不会产出 NaN，但 `update` 是公共入口。建议入口做 `math.isfinite` 校验，非有限值按 0 处理。

### P3-3 `CredentialLease.expired()` 写入 `revoked_at` 但不写 `revoke_reason`
- `platform/tidal/lease.py:130-133`：让 EXPIRED 行看起来像被吊销，审计/排查语义混乱；`sweep_expired` 也写 `revoked_at`。建议增加 `expired_at` 或明确复用。

### P3-4 审计 canonical JSON 的 `default=str` 使不可序列化 payload 的哈希依赖对象字符串表示
- `platform/tidal/audit.py:24-46`：同一逻辑 payload 在不同版本/进程中可能得到不同字符串，导致链校验假阳性。建议在写链前强制 payload 为纯 JSON 类型。

### P3-5 Pydantic 校验器内抛 `tidal.errors.ValidationError`（非 ValueError）
- `platform/tidal/config.py:138-158`、`platform/tidal/scheduling_policy.py:321-324`：pydantic 不会包装该异常，启动/解析错误的类型与调用方预期不一致。建议在 validator 内 `raise ValueError(...)`。

### P3-6 PG 适配器反向依赖 `services.apiserver.audit_anchor`
- `platform/tidal/adapters/pg_anchor.py:17`、`pg_worm.py:21`、`s3.py:30`：域适配器依赖服务层，破坏“platform 纯域、服务依赖 platform”的方向（且测试导入更脆弱）。建议把 `WormViolation/AuditAnchor/AuditIntegrityError` 下沉到 `tidal.errors`/`tidal.ports`。

### P3-7 `DATA_CLASS_METADATA` 与 `LEVEL_ALLOWED_ZONES` 对 L2 的允许域不一致
- `platform/tidal/sovereignty.py:69-74` 的 L2 含 Z4，`:86-123` 元数据写 `["Z1","Z2"]`。对外展示与硬校验不一致，建议单一来源。

### P3-8 `PgQueueRepo.position` 只返回全局位次，契约要求“租户内 + 全局”
- `platform/tidal/adapters/pg.py:295-299`、`pg_sql.py:93-116`：`position()` 返回单一全局序号；API 若展示租户内位置会错误。建议返回结构或新增 `tenant_position`。

### P3-9 `S3CheckpointStore.put_object` 不对 key 做 URL 编码
- `platform/tidal/adapters/s3.py:290-296`：仅去掉前导 `/` 并拒绝 `..`；包含空格/`#`/`?`/非 ASCII 的 key 会生成错误 URL 且 SigV4 签名不匹配。建议按 path segment 编码并复用 `_SEGMENT_RE`。

### P3-10 `VolumeControl.resume(tenant_id=None)` 在仍有租户暂停时丢弃 `drain_on_pause`
- `platform/tidal/scheduling_policy.py:206-219`：解除全局暂停会把 `drain_on_pause` 置 False，但 `paused_tenants` 可能非空，暂停语义不一致。建议 `drain_on_pause = self.drain_on_pause and bool(remaining)` 而非直接 False。

---

## 附：验证与测试观察

- **已读测试**：`platform/tests/unit/domain/{test_calendar,test_headroom,test_fairshare,test_models,test_statemachine}.py`、`platform/tests/unit/vault/{test_lease,test_lease_edges,test_vault_use,test_vault_lease_integration}.py`、`platform/tests/unit/adapters/{test_memory_adapters,test_pg_repos_fake,test_pg_unit}.py`、`platform/tests/unit/workflow/test_workflow_compat.py`。
- 测试对 P2-5/P2-6 的现状有固化（`test_calendar` 以 20:00 为主、`test_headroom` 断言 0.35/0.20），说明是“实现与契约漂移”而非测试失败；修契约或改实现需同步测试。
- **覆盖缺口**：没有“吊销 vs 续租并发”、“租约过期后再次使用”、“org_unit 租户 PG 往返”、“Task 治理字段往返”、“并发续租超过 max_renews”的测试；P0-1/P1-4/P0-2/P0-3 均因此未被发现。
- **未直接执行构建/测试**（本次为只读审计），结论基于代码路径与现有测试断言交叉验证。