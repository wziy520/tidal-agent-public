# 架构决策记录 ADR-016：迭代 6 最终闭合（工作流生产宿主 / 真实 PG 绿 / 文档回写）

> 本文件是 [`ADR-012-015-iter3-4.md`](ADR-012-015-iter3-4.md) 的 additive 补充。
> 日期：2026-11-23 ｜ 状态：Accepted（本轮已落地）｜ 对应评审：`plans/reviews/iteration6-review.md` §9 #1/#2/#4。

## ADR-016-1 135 工作流的生产执行宿主：沙箱 Job 执行 DAG，runner 负责路由与信任

- **背景**：iter6 评审确认 `WorkflowRunner.on_admitted`、`WorkflowRegistry.load`、`build_handlers`
  在非测试代码中无生产调用；`runner/main.py` 不注入 catalog/handlers，`agent-runtime/main.py` 仍只按
  `task_type` 取单一 legacy handler。135 个定义“可加载可测试”但部署后不可执行。
- **决策**：
  1. **执行宿主 = 沙箱 Job（agent-runtime）**。新增 `tidal_runtime/workflow_host.py`：启动时
     `WorkflowRegistry.load(domain_handlers=…)` 加载 135 定义，装配共享步骤库 + 大型科技制造企业 55 + 大型科技制造企业 93 领域插件，
     通过共享 `WorkflowEngine` 在 Job 内执行 DAG。任务显式 `workflow_id` 严格解析；仅 `task_type` 且多义时
     回退 legacy 单 handler（**保留 legacy 兼容，默认路由到工作流引擎**）。
  2. **runner = 路由 + 信任分类 + 组合根装配**。`services/runner/workflow_host.py` 在 runner 启动时加载
     同一 catalogue 并包装为 `ProductionWorkflowCatalog`（显式 id 严格、legacy 多义回退）；`wiring/production.py`
     在注入 catalog+handlers 时装配 `WorkflowEngine`；仅当部署注入 `workflow_context_factory` 时才构造进程内
     `WorkflowRunner`（嵌入式/单进程宿主与生产 e2e）。生产 runner 不执行步骤，避免控制面运行不可信代码。
  3. **失败关闭**：若 runner 未安装 catalogue 而任务显式声明 workflow，`classify_trust` 以
     `workflow_unresolved=True` 判为 `untrusted`，强制 gVisor；绝不因“查不到定义”降级 runc（P0-3 延伸）。
     在 Job 内，显式 `workflow_id` 但定义不可用（禁用/缺包/未知 id）时直接 exit 1，**绝不**降级到 legacy
     单 handler 执行（避免用错误处理器跑工作流参数）。
  4. **检查点/退出码贯通**：引擎检查点写入任务前缀 `checkpoints/workflow/`（步骤 blob + 原子
     `checkpoint-latest.json`），步骤保存即回填 runtime heartbeat 的 `checkpoint_step/latest_checkpoint_uri`；
     审批挂起与 drain 均 exit 75，可被 runner requeue 后从检查点恢复；重试耗尽保留 `retryable` 分类映射 exit 2。
- **理由**：spec 13 §7 明确 `WorkflowEngine.run` 在沙箱内；把步骤执行留在 Job 才能继续使用 gVisor、
  任务令牌与 JIT 凭据。runner 只做信任/路由决策，最小化控制面攻击面。
- **备选**：runner 进程内执行 DAG（违反沙箱隔离，且缺少任务级 LLM/MCP 令牌）；仅测试级接线（iter6 判定不闭合）。
- **后果**：runner 镜像需与 agent-runtime 包共存才能做 workflow-aware 信任分类；未共存时仍安全（untrusted）。
  agent-runtime wheel 现打包 `domain_handlers` 与 `workflows/`（`tidal_runtime/workflows/`），并新增
  `pyyaml`/`jsonschema` 运行依赖。
- **证据**：`agent-runtime/tidal_runtime/{workflow_host,main}.py`、`platform/services/runner/workflow_host.py`、
  `platform/services/wiring/production.py`、`platform/tests/integration/test_workflow_production_e2e.py`（真实引擎跑
  US-301/US-401 + legacy 回退 + 信任失败关闭）、`agent-runtime/tests/test_workflow_host.py`（135 加载、沙箱执行、
  exit 码映射、检查点布局）。

## ADR-016-2 真实 PG 红测对齐：policy 默认语义 + changeset 时钟

- **背景**：iter6 在真实 PG 上确定性 2 红：①`test_pg_scheduling_policy` 仍断言无行时 `load() is None`，
  而 P2-10 修复后返回 `default_policy()`；②`test_pg_changeset_e2e` 用固定 `Clock`，`create_plan` 与
  `preview/execute` 共享同一 `updated_at`，被 P2-4 的严格 `<` CAS 正确判 stale。
- **决策**：
  1. policy 集成测试对齐“无持久化覆盖 = 内置策略生效，行版本仍为 0”。
  2. changeset e2e 的测试时钟改为 **DB seed + 单调递增**：`SELECT now()` 取基准，每次 `now()` 前进 1µs；
     与域核心 CAS（`updated_at = now()`、DB 时钟）语义一致，同时保证严格 CAS 可验证。生产代码不改
     （严格 CAS 是丢失更新防护，`<=` 回退会重新打开竞态）。
- **理由**：两处均为测试与实现语义漂移，不是实现缺陷；用与生产一致的时钟模型验证，避免“测试通过靠放松 CAS”。
- **后果**：真实 PG 集成套件恢复 0 红；`PgChangesetStore` 的严格 CAS 保持。
- **证据**：`platform/tests/integration/test_pg_scheduling_policy.py`、
  `platform/tests/integration/test_pg_changeset_e2e.py`（`DbMonotonicClock` + `_db_now`）。

## ADR-016-3 文档与验收口径回写

- **决策**：README 交付状态、runbook 工作流生产部署节、本 ADR 随代码回写；`MATURITY.md` 迭代表仍由架构方维护，
  本轮不修改。对外口径以“全量测试 0 失败 + 真实 PG 集成 0 红 + 135 生产 e2e 通过 + ruff 绿”为准。
- **后果**：评审 D1/D2/D8/D9 的剩余缺口（生产接线、2 红、文档陈旧）全部闭合，成熟度具备 96+ 安全边际。