# 调度链路逻辑审计：scheduler + watchdog + runner

> 审计范围：`platform/services/{scheduler,watchdog,runner}/**`（含其直接依赖的 `platform/tidal/**` 与 `platform/services/{wiring,policy}` 接线）。
> 基准：`plans/specs/01a-domain-contract.md`、`01-domain-scheduler.md`、`02-runtime-isolation.md`、`14-product-decisions.md`、`12-scheduling-policy-control.md`。
> 方法：逐文件追踪真实调用路径（loop → admission → dispatch → runner HTTP → informer → reconciler → event/queue），不报无法触发的理论问题。
> 结论：**scheduler 在真实 PostgreSQL 上存在 1 个阻断级缺陷，另有 1 个队列回收缺失会永久丢失任务；runner 的检查点/预抢占链路与命名空间租约有系统性断点。** 详见下。

## 统计

| 级别 | 数量 |
|---|---|
| P0 阻断/安全/数据丢失/正确性致命 | 2 |
| P1 功能缺陷 | 9 |
| P2 边界/竞态/竞态性正确性 | 12 |
| P3 Cosmetic / 可观测性 | 7 |
| **合计** | **30** |

---

## P0 — 阻断 / 数据丢失 / 正确性致命

### P0-1 scheduler 在真实 PG 上每一次状态迁移都会抛 Conflict（CAS 与 upsert 的时钟互斥）

- **位置**：`platform/services/scheduler/adapters/pg.py:72-101`、`platform/services/scheduler/sql.py:94-115`（`CAS_TASK_SQL`，第 97 行 `updated_at = now()`）、`platform/tidal/adapters/pg.py:133-156`（第 144 行 `where=TaskRow.updated_at <= excluded.updated_at`）。
- **机制**：
  1. `PgSchedulerTaskStore.cas_transition` 先执行 `CAS_TASK_SQL`，SQL 内把 `updated_at` 设为数据库事务时间 `now()`（`transaction_timestamp()`）。
  2. 紧接着在同一事务里调用 `PgTaskRepo.save(updated, session=session)`，其 `excluded.updated_at` 是 Python 侧传入的 `now`（`Task.transition` 写入的 `updated_at`）。
  3. `save` 的 `ON CONFLICT ... DO UPDATE ... WHERE tasks.updated_at <= excluded.updated_at` 判定用的是步骤 1 刚写入的“库内 now()”与新行的“Python now”。事务开始时间严格晚于 Python 取 `now` 的时刻，故 `tasks.updated_at > excluded.updated_at` → `WHERE` 为假 → 不更新、`RETURNING` 为空 → 抛 `Conflict("stale task update ...")`。
- **触发场景**：生产 wiring（`scheduler/main.py:96` 使用 `PgSchedulerTaskStore`）下任意一次 `QUEUED→ADMITTED`、`QUEUED→EXPIRED`、事件消费迁移。`_safe` 会把异常记为 `cycle_error` 并吞掉，结果是**调度器一个任务都无法准入**，且表现为“周期错误”而非显式崩溃。
- **为何现有测试未发现**：`tests/unit/scheduler/test_pg_adapters.py` 使用 `FakeTaskRepo.save` 与 `FakeSession`，绕过了 `PgTaskRepo.save` 的 `WHERE`；`tests/integration/test_pg_integration.py` 未覆盖 `PgSchedulerTaskStore.cas_transition`。
- **修复**：`CAS_TASK_SQL` 改为 `updated_at = CAST(:now AS timestamptz)`（与 Python 时间同源），或让 `cas_transition` 的 `save` 路径跳过 `updated_at` 谓词（例如给 `PgTaskRepo.save` 增加 `guard_updated_at=False` 入口）。并补一条真实 PG 集成测试：连续两次 CAS 迁移必须都成功。
- **分级依据**：阻断全部调度写入，属“正确性致命 + 阻断”。
- **核验提示**：以上为静态推演（时钟序关系确定），仍建议用真实 PG 集成测试复现确认。

### P0-2 队列 CLAIM 行永不回收：崩溃/异常/失主后任务永久从队列消失

- **位置**：`platform/services/scheduler/adapters/pg.py:216-220`（`reclaim_expired` 已实现但**无任何调用方**）；`platform/tidal/adapters/pg_sql.py:80-91`（`RECLAIM_SQL` 同样无调用方）；出队只取 `state='QUEUED'`（`DEQUEUE_HEADS_SQL`/`DEQUEUE_FILL_SQL`，pg_sql.py:23-78）。
- **机制**：`dequeue_batch` 先把候选行提交为 `CLAIMED`（带 30s `claim_expires_at`）。正常路径靠 `complete()`/`requeue()` 收尾；但以下任一情况会留下永久 `CLAIMED` 行：
  - `loop_phases._admission` 在 `dequeue_batch` 之后、`requeue_unselected` 之前抛异常（`_tasks_for`/`_quota_exclusions`/`dispatch`/`requeue_unselected` 任一失败）。`_safe` 只记错误，不补偿认领。
  - 进程被 SIGKILL / 滚动重启 / leader 失主发生在批次中途。
  - `dispatch` 因 `FenceGuard.before_launch()` 失败提前返回，未被处理的那部分 `selected` 行保持 `CLAIMED`。
- **后果**：过期认领只由 `RECLAIM_SQL` 恢复，而它从不被调用；`CLAIMED` 行不满足任何出队条件，于是这些任务（tasks 表仍是 `QUEUED`）**永远不会再被调度，且无自愈路径，只能人工改库**。
- **修复**：在 `SchedulerLoop.run_once` 周期开头（leader 确认后）调用 `repos.queue.reclaim_expired()`（带 metrics）；并在 `_admission` 中用 `try/finally` 保证 claim 清理（或在异常分支对 `candidates` 全部 `requeue`）。
- **分级依据**：任务静默丢失 + 无恢复，属“数据丢失/阻断”。

---

## P1 — 功能缺陷（应合并前修复）

### P1-1 检查点 URI/step 从未被 runner 持久化，exit 75 预抢占一律判为 FAILED

- **位置**：`platform/services/runner/heartbeat.py:54-79`（`record` 完全忽略 `heartbeat.checkpoint_step` 与 `heartbeat.state`；`record_heartbeat` 只写 `last_step/tokens/cpu`），`platform/services/runner/models.py:13-23`（`HeartbeatIn` 携带 `checkpoint_step` 但被丢弃）；`platform/services/runner/reconciler.py:209`（`has_checkpoint=bool(meta.checkpoint_uri or task.checkpoint_uri)`）；`platform/services/runner/decisions.py:47-62`。
- **机制**：生产链路中 `RunMetadata.checkpoint_uri` 只会由 `_ensure_meta`（launcher.py:248）从 `task.checkpoint_uri` 复制，而 `task.checkpoint_uri` 只在 reconciler 从 `meta.checkpoint_uri` 回写（reconciler.py:256-258）——二者互为来源、初始均为 `None`。心跳也不写 URI。于是 `has_checkpoint` 恒为 False。
- **后果**：任何 exit 75（排水/抢占）都会走 `_preemption_plan(has_checkpoint=False)` → `TerminalPlan((FAILED,), error="checkpoint_missing")`。即使 agent 已在 S3 写好检查点，任务也会被判为不可恢复的 FAILED，**核心的 checkpoint→requeue→resume 能力实际不可用**；同时 `_update_meta` 的 `with_preemption` 也永远拿不到 URI。
- **修复**：心跳落库时用 `checkpoint_prefix + step` 重建 checkpoint URI 并写入 `RunMetadata.checkpoint_uri/checkpoint_step`（`with_checkpoint` 已有），或提供 agent 上报 checkpoint URI 的端点；`record` 应使用 `heartbeat.checkpoint_step`。

### P1-2 单周期可突破租户 `max_concurrent`（准入名额未扣除剩余并发）

- **位置**：`platform/services/scheduler/loop_phases.py:85-95`（`compute_exclusions` 只排除“已达上限”的租户）、`platform/services/scheduler/policy.py:115-125`（`per_tenant_max_picks` 只返回 rate override）、`platform/services/scheduler/admission.py:211-229`。
- **机制**：租户当前 active=19、上限=20 时不被排除；`choose_batch` 的 `capacity_slots=plan.batch_size`（可高达 500），`max_picks` 仅受 `rate_per_cycle` 限制（默认 None → 不限）。因此单周期可为该租户选中最多 `PER_TENANT_CAP=50` 个任务，直接把 active 从 19 推到 69。
- **后果**：租户并发配额形同虚设，ResourceQuota/密度上限被穿透。
- **修复**：`max_picks[tenant] = min(rate_override 或 ∞, max_concurrent - active[tenant])`（或 `tenant_concurrency_cap - running_counts`），并在 `compute_exclusions` 之外于选择阶段硬约束。

### P1-3 watchdog 紧急保持永不解除；scheduler 又完全忽略 watchdog 的 `admittable`

- **位置**：`platform/services/watchdog/loop.py:110-121`（只在 `triggered` 时 `force_pause`，全仓无 `clear_emergency_hold()`/`hold_active()` 的生产调用），`platform/services/watchdog/gate.py:111-112,128-134`；对照 `platform/services/scheduler/loop.py:178-195`（scheduler 只用 `gate.snapshot.headroom` 自建 `Hysteresis`，从不读 `snapshot.admittable`/`window_open`/`emergency`）。
- **机制**：一次紧急触发后 `GateController._emergency_hold=True` 永久保持，发布出的 `HeadroomSnapshot.admittable` 永久为 False（看板/API 永远“不可准入”）；而 scheduler 因为自行用 headroom 重算，emergency hold 对实际准入**没有作用**。两条路径结论相反。
- **修复**：watchdog loop 依据 `detector.hold_active(now)`/`_hold_s` 到期调用 `gate.clear_emergency_hold()`（并尊重 operator 清除）；scheduler 应把 `gate.snapshot.admittable` 作为 `admittable` 的必要条件之一（`admittable = default_ok and tp8_ok and gate.snapshot.admittable and not stale`），避免双份滞回漂移。

### P1-4 Job informer 只捕获 UpstreamError：其它异常直接杀死 informer，陈旧 resourceVersion 永不重置

- **位置**：`platform/services/runner/informer.py:117-150`；`platform/services/wiring/production.py:192-196`（`start()` 创建 task 后无重启/监控）。
- **机制**：
  - `run()` 只 `except UpstreamError`。若 gateway 抛 `ForbiddenError`/`NotFound`/`Conflict`（均非 `UpstreamError`，见 `runner/gateway.py:89-97`）或 SDK 的其它异常，`run()` 直接退出，后台任务静默结束，**之后所有 Job 终态都不再被处理**，任务永久停在 ADMITTED/RUNNING。
  - 断线重连始终携带上一次的 `resource_version`；当该 rv 因 etcd 压缩/长时间中断而失效（watch 返回 410），会一直用同一陈旧 rv 重连并持续 410，从不回退到 `resource_version=None` + LIST。
- **修复**：`run()` 增加兜底 `except Exception`（记录并重建 watch，不退出），并在 `UpstreamError` 中识别“410/resource version too old”后清空 rv；给 informer task 加 supervisor（`add_done_callback` 重启 + readiness 暴露）。

### P1-5 workflow engine 未接线（生产路径 `WorkflowRunner`/`WorkflowEngine` 从未被构造）

- **位置**：`platform/services/runner/workflow_engine.py:265,743`；全仓 `services/wiring`、`runner/launcher.py`、`runner/main.py` 均无引用（仅 `platform/tests/unit/workflow/*` 引用）。
- **后果**：13/13a/13b 的 135 个工作流定义在运行时根本无法执行；`on_admitted` 无人调用，runner admit 路径仍是“单 handler Job”，与“workflow engine 接线”目标不符。
- **修复**：在 `build_production_runtime` 里构造 `WorkflowEngine` + `WorkflowCatalog` + `WorkflowRunner`，由 `on_job_event` 的 RUNNING/ADMITTED 分支或 Job 内的 runtime 入口接入；并补端到端接线测试。

### P1-6 命名空间租约引用计数在重试/抢占路径泄漏

- **位置**：`platform/services/runner/launcher.py:134,146-152`（每次 Job 不存在就 `acquire_for` → `refs+1`）；`platform/services/runner/reconciler.py:277-290`（`_run_terminal_hook` 只对 SUCCEEDED/FAILED 调用）；`platform/services/wiring/production.py:391-398,419`。
- **机制**：重试链（FAILED→QUEUED）与预抢占链（CHECKPOINTED→PREEMPTED→QUEUED）的终态不是 SUCCEEDED/FAILED，`release_task` 不被调用；下一次重新 launch 再次 `acquire_for`。`PooledNamespacePool._leases` 按 task_id 只保留最新租约，因此每次重试净增一个未释放的 ref。
- **后果**：`refs>0` 永不归零 → `prune()` 永不回收、`in_use` 指标长期虚高；`cleanup_task_objects`（每任务 SA/NP）也不清理。
- **修复**：在“任务离开本 attempt”的时机（requeue/preempt/delete_job）释放当次租约，而不是只在终态；或把 release 挂到 `_update_meta(plan.delete_job)` 分支。

### P1-7 配额使用量每周期全表扫描（最高 10 万行，按祖先链 × 租户重复）

- **位置**：`platform/services/policy/quota_gate.py:180-203`（`usage_from_tasks_async` 固定 `task_repo.list(None, None, 1, 100_000)`），`quota_gate.py:57-71,109-136`（每个祖先单元都调用一次）；scheduler 接线 `platform/services/scheduler/main.py:182-186`、`loop_phases.py:96-98`。
- **机制**：每个 5s 调度周期、对每个有 `org_unit_id` 的租户、对其每个祖先，都拉取最多 10 万条任务到进程内再过滤。
- **后果**：10²–10³ 租户时是 O(租户×链深×10万) 的每周期 I/O/内存爆炸，直接违背“无无界数据拉取”，也是 1000 并发目标的硬瓶颈。
- **修复**：改为按 `org_unit_id` + 状态 + 当日区间做聚合 SQL（`count(*)/sum(cpu_seconds)/sum(tokens_used)`），一次查询返回所有祖先单元的用量；或缓存 per-tenant 用量一个周期。

### P1-8 租户日 CPU/token 硬配额在准入时从未生效

- **位置**：`platform/services/scheduler/loop_phases.py:91`（只传 `tenants, running_counts`），`platform/services/scheduler/admission.py:211-229`（`usage` 形参支持日配额但调用方恒为 `None`）。
- **后果**：`TenantQuota.daily_cpu_hours` / `daily_tokens` 只在别处（如有）生效，调度准入只检查并发数，日配额可被无限突破；与 Spec 01 §3.1 “daily hard quota” 不符。
- **修复**：准入前从 UsageRepo/任务聚合拿到当日用量并传入 `compute_exclusions(..., usage=...)`。

### P1-9 预抢占（band preemption）无超时补偿，且可能过量抢占

- **位置**：`platform/services/scheduler/policy.py:134-183`（`victims` 与 `high_priority_pending` 数量无关，最多 `max_batch=100`），`platform/services/scheduler/loop_phases.py:346-375`（直接 `signal_drain`，只记入集合）。
- **机制/后果**：
  - 只要队列里有 1 个高 band 任务，也可能一次 drain 最多 100 个低 band 运行任务（`victims[:max_batch]`），浪费大量已完成工作。
  - band 抢占与窗口 drain 的 `signal_drain` 不走 `PreemptionExecutor`，`compensate_timeouts` 完全不覆盖它们；若 agent 未退出，低 band 任务会一直占槽，高 band 任务永远等不到资源，且同一任务因在 `_band_drained` 里不会再被 drain。
- **修复**：`victims` 数量以 `len(high_priority_pending)`（按 slot 需求）为上界；把 band/window drain 也纳入 `PreemptionExecutor` 跟踪与超时 cancel→requeue。

---

## P2 — 边界 / 竞态 / 正确性

### P2-1 `_drained` / `_band_drained` 只增不减，污染后续窗口
`platform/services/scheduler/loop.py:162-163`、`loop_phases.py:189-199,337-375`。集合跨窗口永久累积：任务上一窗口被 drain、之后 requeued 并重新运行，在下一窗口因 id 仍在集合中而**不会再被 drain**（违反排水语义），同时内存无界增长。修复：在任务离开 RUNNING 或窗口关闭时清理对应 id。

### P2-2 终态事件处理非幂等，重复/迟到事件会 InvalidTransition 并进死信
`platform/services/runner/reconciler.py:179-245,261-264`。`_apply_plan` 直接对当前状态应用 `plan.chain`：若事件被重投（informer 重试、崩溃后 replay）或任务已被 scheduler 置为 CHECKPOINTED，则如 `CHECKPOINTED→CHECKPOINTED`/`SUCCEEDED→SUCCEEDED` 非法迁移，抛异常→重试→死信；任务状态可能停滞。修复：入口判断 `task.is_terminal` / 当前状态是否已在目标链内，命中即幂等返回。

### P2-3 exit 76 路由两处实现矛盾
`platform/services/runner/decisions.py:90-91`（76 → `FAILED "runtime_timeout"`，不重试）vs `platform/services/scheduler/events.py:54-55,294-297`（76 ∈ `RETRYABLE_EXIT_CODES`，FAILED→QUEUED 重试）。生产实际生效的是 runner（scheduler 的 state/usage 分支收不到 runner 事件，见 P2-9），因此“超时自杀”永不重试，与契约 §11 的可恢复语义不一致。修复：统一为可重试（或明确文档化为终态）并删掉死路径。

### P2-4 心跳节流使用客户端自报 `ts`，可被伪造/时钟漂移卡死
`platform/services/runner/heartbeat.py:64,81-85`。`_should_write` 用 `heartbeat.ts`（agent 可控）与 `meta.last_heartbeat_at` 比较：agent 报未来时间后，`elapsed` 为负，后续心跳不再落库（checkpoint/usage 跟踪停摆）；报过去时间则每次写。修复：用服务端 `now` 节流，并校验 `ts` 合理窗口。

### P2-5 重新 launch 时 `_ensure_meta` 重建元数据，`preemptions` 计数被清零
`platform/services/runner/launcher.py:230-252`。重试/抢占后 `meta.job_name` 被置空，重新 launch 时构造全新 `RunMetadata(preemptions=0, ...)`，`max_preemptions`（默认 10）预算永不耗尽，可无限抢占；同时丢弃 `drain_reason/last_heartbeat`。修复：在现有 meta 上 `model_copy(update=...)`，保留 `preemptions` 等累计字段。

### P2-6 两段式出队的“每租户队首”阶段缺排序，租户多时会饥饿
`platform/tidal/adapters/pg_sql.py:25-46`：`active_tenants` 无 `ORDER BY`，`heads` 的 `LIMIT :limit` 直接截断任意子集。当活跃租户数 > limit 时，未被选中的租户当周期没有队首（本应保证每租户一条），且每周期选择不确定，可能长期饥饿。修复：`heads` 外层按某种公平键（如 `ROW_NUMBER()`/最近入队时间/租户轮转键）排序后截断。

### P2-7 准入路径 N+1 查询（每周期 O(租户 + 候选) 次往返）
`platform/services/scheduler/loop_phases.py:88-90`（每租户一次 `count_active`）、`312-318`（`_tasks_for` 对每个候选一次 `tasks.get`，候选上限 1000）、`413-416`（`_publish_live` 再逐租户 `count_running`）。5s 周期、1000 并发下是数千次小查询，需批量化（一次 `GROUP BY tenant_id` + `WHERE task_id = ANY(...)`）。

### P2-8 ADMITTED resync 使用迁移前 `attempts`，重试预算少算一次
`platform/services/runner/reconciler.py:185-217`：resync 时 `task.transition(RUNNING)` 会把 `attempts+1`（`tidal/models.py:120-125`），但 `decide_terminal(attempts=task.attempts)` 仍用旧值。首次运行即缺 RUNNING 写回的场景下可多给一次重试。修复：用 `current.attempts`。

### P2-9 runner 的状态/用量事件只进 PG `task_events`，scheduler 的 Redis 事件消费者收不到
`platform/services/scheduler/events.py:141-179` 期望消费 `state`/`usage` 事件，但全仓只有 watchdog 向 `tidal:sched:events` `xadd`（`watchdog/publish.py:52-64`）；runner 生产使用 `PgEventSink`（只写 `task_events`）。因此 `_handle_state`/`_handle_usage`/`_handle_failed` 是死分支，`tasks.tokens_used/cpu_seconds` 不会被事件更新（仅影响用量/审计一致性）。修复：明确单一事件通道（runner 同时 xadd，或 scheduler 消费 PG outbox），并删除/接通死分支。

### P2-10 策略热加载的版本栅栏无法表达“回滚/删除/默认策略”
`platform/services/scheduler/policy.py:24-31,55-73`：仅接受严格更大 version；PG 侧删除行后 `load()` 返回 `None`，运行时会永远保留旧策略；`PgPolicyStore.load` 在无行时也不用 `default_policy()`，导致 P0/P1/P2 默认 band 与默认 VolumeControl 未生效（`enforced=False` → `policy=None`）。修复：支持 tombstone/版本比较包含删除，或在 store 无行时回落到 `tidal.scheduling_policy.default_policy()`。

### P2-11 workflow engine 的 checkpoint 存储非原子、非租户前缀、无校验
`platform/tidal/adapters/s3.py:254-258`（`put` 单次写 `checkpoints/<task_id>/<step>.bin`，无 tenant 前缀、无 latest 指针/sha），`platform/services/runner/workflow_engine.py:495-518,520-570`（`_restore` 仅 json 解析 + workflow_id/version/params_hash 校验，无 sha）。与 agent-runtime `clients/checkpoints.py` 的“step 文件 + latest 指针 + sha 回退”两步原子写不一致。修复：workflow engine 复用同一两段写/恢复实现，并把 key 收敛到 `<tenant>/<task>/` 前缀。

### P2-12 `requeue_task`（SQL）无状态守卫，回滚时可能把已 ADMITTED 的队列行重置为 QUEUED
`platform/services/scheduler/sql.py:58-69`（`REQUEUE_TASK_SQL` 无 `state` 条件），`platform/services/scheduler/dispatch.py:210-230`（`_rollback` 在 CAS 返回 `None` 时仍 `requeue_task`）。launch 超时但 runner 实际已建 Job/已置 RUNNING 时，CAS 失败却仍重开队列行，造成多余出队/重复准入（依赖 runner get-or-create 才未产生双 Job）。修复：`_rollback` 仅在 `rolled is not None` 时 requeue；SQL 增加 `state IN ('QUEUED','CLAIMED')`。

---

## P3 — Cosmetic / 可观测性 / 低风险

1. **TP8 滞回复用聚合 headroom**：`watchdog/gate.py:109` 与 `scheduler/loop.py:186-190` 都用同一 `headroom` 计算 tp8 gate，`tp8` 无独立池信号；`tp8_gate_enabled` 打开后行为等同默认门（阈值不同但输入相同），与“pool_thresholds tp8=0.35”语义不符。
2. **`RedisGateStateStore.write` 从不写 `emergency`**（`scheduler/adapters/redis_state.py:90-102`），但 `read` 会解析 `payload["emergency"]`（:84-86）；`GateState.emergency` 永远 False，scheduler 也无法据此拒载。
3. **`available_slots` 上报语义偏小**：`loop_phases.py:430-434` 在无 policy limiting 时用 `plan.batch_size`（本周期准入数）而非 `capacity_slots - active`，看板低估剩余容量。
4. **`SchedulerMetrics.set_admission_batch` 定义但从未调用**（`scheduler/metrics.py:174`），`tidal_scheduler_admission_batch` 恒为 0。
5. **`EmergencyPublisher` 先 claim nonce 再 publish**（`watchdog/publish.py:119-133`）：发布失败则该 nonce 已占用且事件丢失（虽然本地已 force_pause）；建议发布成功后再 claim 或失败释放。
6. **挖矿检测在 LLM 指标 stale 时误报**：`watchdog/signals.py:160-168` 的 `llm_requests_per_s` fail_value=0，`emergency.py:83-88` 只要 CPU 高即判定 mining，会在指标缺失时产生误告警。
7. **窗口刚打开的整周期批量恒为 0**：`scheduler/admission.py:84,97-103`（ramp=0）；若调度器恰在窗口中途重启则 `_window_opened_at=None` → ramp=1.0 直接满速（不对称）。属可接受的设计，但建议对“重启后不重新 ramp”加注释/测试。

---

## 交叉核对（基准一致项）

- **leader 选举/续租/fence**：`RedisLock.renew/release` 用 Lua 做 token 比对，`is_held` 比对 token；`RedisFence.next()` 用 `INCR` 单调递增；`FenceGuard.token = owner:fence` 且随 CAS 写入 `lease_owner`。双 leader 防护逻辑正确（`confirm()` 在每次写前复核）。未发现双 leader 缺陷。
- **watchdog fail-closed**：`compute_headroom` 用 `min`、缺失信号记 0、Prometheus 失败/空结果/NaN 全转 stale（`watchdog/prometheus.py:104-125`、`signals.py:200-240`），与合同一致。
- **runner gVisor 强制**：`sandbox.classify_trust` 对 `CODE_DEV/CODE_EVAL/DATA` 与请求执行的 params 一律 untrusted，`renders/job._pod_spec` 仅在 untrusted 注入 `runtimeClassName`，未知 trust 抛错 fail-closed；`SandboxPreflight` 在 RuntimeClass/节点缺失时拒绝而非回落 runc。与 02-runtime §3.4 一致。
- **渲染安全上下文**：非 root、只读根文件系统、drop ALL、digest 固定、SSA field manager、租户前缀（artifact/presign）均已实现；`PresignService.normalize_key` 做了前缀绑定 + `..` 拒绝。
- **终态 0/1/2/75 路由**：`decisions.decide_terminal` 与状态机迁移表匹配（76 见 P2-3）；`_handle_terminal` 对 ADMITTED 做了 RUNNING 重同步。
- **workflow 拓扑/恢复**：`TERMINAL_STEP_STATES={DONE,SKIPPED}` 保证失败步骤的下游不会被执行；`_restore` 校验 workflow_id/version/params_hash 且把 RUNNING 归零为 PENDING，方向正确（存储层见 P2-11）。

## 建议的修复顺序

1. **P0-1**（真实 PG CAS 时钟）与 **P0-2**（reclaim 接线）——先补真实 PG 集成测试，再上线。
2. **P1-1**（checkpoint 持久化）+ **P1-2**（租户并发上限）——直接决定“预抢占/配额”两个核心承诺是否成立。
3. **P1-3/P1-4**（看门狗/告警/watch 自愈）与 **P1-7/P1-8**（配额性能与日配额）。
4. **P1-5/P1-6/P1-9** 与 P2 系列按迭代排期。