# 工作流引擎 + 135 定义 + 领域 handler + 安全/数据主权 逻辑审计

> 审计对象：`platform/services/runner/workflow_engine.py`、`platform/tidal/workflow.py`、
> `agent-runtime/tidal_runtime/{step_handlers,workflow_registry}`、`agent-runtime/domain_handlers/{mfg,rnd}`、
> `agent-runtime/workflows/{mfg,rnd}`（135 个定义），以及 ABAC/PEP、egress、gVisor、WORM/Merkle/KMS、
> 分级/租户/跨域流动相关实现。
> 基准：`plans/specs/13-workflow-framework.md`、`13a`、`13b`、`10-enterprise-enhancements.md`、`14-product-decisions.md`。
> 方法：静态追踪真实调用路径 + 加载全部 135 定义做契约比对 + 运行相关单测。只列可触发问题。

## 统计

| 级别 | 数量 | 含义 |
|---|---|---|
| **P0** | 7 | 阻断（135 工作流不可执行）、安全、数据主权 |
| **P1** | 15 | 功能错误（必失败 / 结果错误 / 治理失效） |
| **P2** | 15 | 边界、竞态、配置降级、次要安全 |
| **P3** | 7 | 一致性 / 可维护性 |
| **合计** | **44** | |

**总判断：** 单测全绿（platform workflow 272、step_handlers 61、大型科技制造企业 fake e2e 272），但测试大量使用
“伪造共享步骤输出”的 FakeEngine/stub，恰好掩盖了真实共享 handler 与 135 定义之间的系统性契约错位。
引擎与注册表均未接入 runner/agent-runtime 生产路径，135 个定义目前是“可加载但不可执行”的配置。
一旦接入，下述 P0/P1 会立即触发。

---

## P0 — 阻断 / 安全 / 数据主权

### P0-1 引擎与注册表未接入任何生产路径，135 个工作流实际不可执行
- **位置**：`agent-runtime/tidal_runtime/main.py:189-197`（只 `register_all()` 后按 `task_type` 取单一 legacy handler）；
  `platform/services/runner/workflow_engine.py:743-771`（`WorkflowRunner.on_admitted` 全仓无调用方）；
  `platform/services/runner/main.py`、`platform/services/apiserver/**`、`platform/services/scheduler/**` 均无 workflow import。
- **触发**：提交任意任务。agent-runtime 永远执行 `tidal_runtime/handlers/{code_dev,...}` 的整包 handler，
  不会查 `WorkflowDef`、不会跑 DAG、不会走共享 step handler。
- **影响**：spec 13 §7 的 APIServer `/api/v1/workflows`、提交时 params_schema 校验、runner ADMITTED→WorkflowDef→Engine、
  产物→distribution 全链路缺失；135 定义 + 55/93 领域 handler 全部是死代码。这直接否决“135 个可执行工作流”目标。
- **修复**：在 runner 或 agent-runtime 明确一个宿主：`register_all()` 后加载 `WorkflowRegistry`（注入 mfg+rnd handler 名），
  `WorkflowRunner.on_admitted` 接入 ADMITTED 路径；APIServer 增加 `/api/v1/workflows` 与 `validate_submission`；
  补一条“真实共享 handler + 真实引擎跑 135 定义”的 CI 测试（替换现有 FakeEngine）。

### P0-2 全部 66 个 大型科技制造企业 工作流在首个 `fetch_context` 必失败：MCP 路径式 tool 被标识符校验拒绝
- **位置**：`agent-runtime/tidal_runtime/step_handlers/fetch_context.py:62-65`；
  `agent-runtime/tidal_runtime/step_handlers/base.py:15,91-92`（`IDENTIFIER=^[A-Za-z0-9][A-Za-z0-9._-]*$`）。
- **触发**：如 `US-401` 的 `mcp://M-07/model-registry/checkpoints?...`，`parse_mcp_ref` 得到 tool=`model-registry/checkpoints`，
  `is_identifier(tool)` 因 `/` 返回 False → `FatalError("invalid mcp context ref")` → s1 FATAL。
- **实测**：135 定义中 144 条 `mcp://server/path` 引用被该校验判非法，覆盖 **全部 66 个 大型科技制造企业 工作流**（脚本逐一验证）。
- **影响**：大型科技制造企业 66/135 工作流 100% 在步骤 1 失败；大型科技制造企业 因使用 `mcp:gitlab#tool` 形式未命中此问题。
- **修复**：`mcp://` 形式的 tool 允许路径段（逐段校验、禁 `..`/绝对路径），或统一改用 `server#tool` 并在加载期规范化；
  增加“加载期用真实 fetch_context 校验所有 context_refs”的测试。

### P0-3 gVisor 可被降级为 runc：信任判定完全看不到工作流里的 `code_run`
- **位置**：`platform/services/runner/sandbox.py:16-18`（不可信类型仅 CODE_DEV/CODE_EVAL/DATA）、
  `sandbox.py:61-71`（`_requests_execution` 只看 task.params 的 `command/execute/...`）、
  `sandbox.py:95-121`；`platform/services/runner/renders/job.py:255-256`（仅 `UNTRUSTED` 才设 `runtimeClassName`）；
  `platform/services/runner/launcher.py:101-111`。
- **触发**：`task_type=review/doc` 且工作流步骤含 `code_run`。实测 9 个：US-407/410/430/432/433/450/457/459/465；
  其 task.params 无 `command/execute` 键 → `classify_trust` 返回 `trusted_readonly` → Job **不带 gVisor runtimeClass**，
  随后 `code_run` 执行任意 allowlist 命令。即使工作流声明 `clearance: L3/L4` 也不影响该判定。
- **影响**：违反“gVisor 不降级 runc”（spec 02 §3.4）；审查/文档类工作流内的代码执行逃逸出强隔离。接入 P0-1 后立即触发。
- **修复**：信任判定必须接收 `WorkflowDef`（任一 `CODE_RUN`/写入类步骤或 L3/L4 clearance → untrusted），
  或在 Registry 加载时把“含执行步骤”写入 WorkflowDef 元数据并在 launcher 消费；增加“review+code_run 必带 runtimeClassName”测试。

### P0-4 密级/数据分级未贯通，且用户可自行降级 data_level（数据主权）
- **位置**：`platform/tidal/models.py:96-98`（Task.data_level 默认 L2，project_id/zone 默认空）；
  `platform/services/apiserver/services/task_submit.py:346-364`（`_build_task` 从不写 data_level）；
  `platform/services/apiserver/authz_dep.py:76,94-103`（PEP-1 取用户 `params["data_level"]`，非法值静默回退 L2）；
  `platform/services/distributor/service.py:123-129`、`platform/services/runner/launcher.py:172,190`
  （PEP-2/egress 用 `task.data_level`，恒 L2）；`platform/tidal/workflow.py:338` 的 `workflow.clearance` 无任何消费者。
- **触发**：提交 L3/L4 工作流（如 US-360/US-465），或用户显式 `params:{"data_level":"L1"}`。
- **影响**：63 个 L3 + 12 个 L4 工作流在调度/egress/分发时都按 L2 处理；用户可把 L3/L4 数据声明为 L1 绕过 PDP 硬拒绝；
  `workflow.clearance` 与 `params_schema` 的分级约束均不生效。属于数据主权核心失效。
- **修复**：提交时以 `WorkflowDef.clearance`/模板分级为准写入 `Task.data_level/zone`，禁止用户下调；
  `validate_workflow_params` 之后由服务端固定分级；PEP-2/分发/egress 统一读取该服务端字段；补负向测试。

### P0-5 `notify` 缺 owner_uid：125 个 notify 步骤必以 FATAL 结束
- **位置**：`platform/services/runner/renders/job.py:62-77`（`_task_spec_payload` 不含 owner_uid）；
  `agent-runtime/tidal_runtime/task.py:42-56`（TaskView 无 owner_uid；TaskSpec 也只有 checkpoint_uri 等）；
  `agent-runtime/tidal_runtime/step_handlers/notify.py:34-36`（无 owner → `FatalError("notify requires an owner uid")`）。
- **触发**：任意含 notify 步骤的工作流（实测 125 个 notify 步骤；大型科技制造企业 尾步普遍是 notify）。
- **影响**：引擎接入后所有这类工作流在最后一步失败，用户收不到结果；引擎级 `_notify` 也因 `uid` 为空静默跳过
  （`workflow_engine.py:630-634`）。连带 file_sync handler（同样依赖 owner）也不可用。
- **修复**：task spec 注入 `owner_uid`（及 tenant/zone/clearance），TaskView 暴露；或在引擎上下文 `with_workflow`
  注入 `owner_uid`；notify 缺失 owner 时降级为平台默认收件人而不是 FATAL。

### P0-6 L4 治理缺口：3 个 L4 工作流无审批门；审批门在生产不可满足、不持久、令牌不被校验
- **位置**：`agent-runtime/workflows/mfg/US-330.yaml`、`US-331.yaml`、`US-332.yaml`（`clearance: L4`，步骤中无 approval_gate）；
  `agent-runtime/tidal_runtime/step_handlers/approval_gate.py:145-147`（无 `approvers` 直接 FATAL）、
  `step_handlers/__init__.py:97-99`（默认 `InMemoryApprovalStore`，无生产实现/批准 API）、
  `approval_gate.py:224-226`（token 为无密钥的确定性 sha256，下游 git_push/file_sync/artifact 均不校验）。
- **触发**：18 个 approval_gate 步骤全部未提供 `approvers`（脚本核验），如 US-465 s2/s5；US-330/331/332 根本没有审批步骤。
- **影响**：所有含审批门的工作流（含 L3/L4）在审批步骤 FATAL；重启后已批准状态丢失；即使拿到 token 也无任何门禁消费，
  审批形同虚设。L4 工作流可在无人工审批下完整跑完。
- **修复**：Registry 对 L4 强制至少双人 approval_gate 且 `approvers` 非空；接入持久化 ApprovalStore + 批准 API（复用现有 approval repo）；
  token 改为服务端签名的短期凭证，并在分发/导出前强制校验；3 个 L4 定义补审批门。

### P0-7 L4 禁导出可被 `params.distribution` 绕过；引擎用任务参数覆盖工作流分发配置
- **位置**：`platform/services/runner/workflow_engine.py:951-960`（`if not params.get("distribution")` 才用 `workflow.distribution`）；
  `platform/tidal/workflow.py:355-362`（L4 只校验 `workflow.distribution(_kinds)`）；
  `platform/tidal/workflow.py:512-517`（JSON Schema 原样交给 jsonschema，未禁 `additionalProperties`/敏感路由键）；
  12 个 L4 定义中 11 个 `additionalProperties: true`（如 US-330.yaml:86）。
- **触发**：提交 L4 工作流时在 params 内附 `distribution:[{kind:"git_push",...}]`（或已声明 `data_level:"L1"`）。
  工作流校验只看自身 distribution，引擎却采用任务 params 的分发目标；PEP-D 又用用户提供的 data_level。
- **影响**：绕过“L4 不得 git_push/file_sync 导出”的模型级约束，构成涉密数据出域通道。
- **修复**：引擎分发目标只允许工作流定义 + 模板白名单，禁止 params 覆盖（或合并后仍以 workflow 为准）；
  `validate_workflow_params` 拒绝 `distribution/context_refs/data_level/zone` 等路由与分级键；L4 定义改 `additionalProperties:false`。

---

## P1 — 功能错误

### P1-1 context_refs 中的 `${...}` 占位符从未解析（203 处 / 114 工作流）
- **位置**：`platform/services/runner/workflow_engine.py:185-191`（`with_workflow` 只 `model_dump`，不做模板替换）；
  `agent-runtime/tidal_runtime/step_handlers/fetch_context.py:59-67`（直接按字面 URI 解析）。
- **触发**：`US-301.yaml:82` 的 `snapshot:s3://${project_space}/...`；`US-407.yaml:10-12` 的 `.../${mr_ref.repo}/${mr_ref.mr_id}/...`。
- **影响**：快照地址/模型注册表 URL 带着 `${}` 进入网关；嵌套参数 `${a.b}` 即使解析也无嵌套取值逻辑 →
  上下文取不到，下游基于空/字面值继续执行。
- **修复**：`with_workflow` / `fetch_context` 调用 `resolve_templates` 并支持 `${a.b}` 路径；无法解析的非 optional 引用 fail fast。

### P1-2 `in: [name]` 简写把标识符当字面量传参（700 处 / 66 个 大型科技制造企业 工作流）
- **位置**：`platform/tidal/workflow.py:243-248`（列表 → `{name: name}`）；
  `platform/services/runner/workflow_engine.py:198-234`（`resolve_inputs` 只处理 `${...}` 与 `step.path`，普通标识符原样返回）。
- **触发**：`US-401.yaml:32-33` 的 `in: [candidate_refs, eval_sets]`；真实引擎把字符串 `"candidate_refs"` 传给 handler，
  而 FakeEngine（`agent-runtime/domain_handlers/rnd/testing.py:641`）用 `merged.get(name)` 正确替换了参数，测试因此掩盖问题。
- **影响**：大型科技制造企业 领域 handler 收到字面量，`rows()/string_list()` 把它当单元素数据处理，输出“看起来成功但基于错误输入”。
- **修复**：`WorkflowContext.resolve_inputs` 对裸标识符按 params → step_outputs 顺序查值；或 Registry 加载期把
  `in:[x]` 规范化为 `inputs:{x:"${x}"}`；增加真实引擎跑 大型科技制造企业 的测试。

### P1-3 共享 handler 输出契约与 135 定义严重不符：264 个声明输出永不产生，164 处下游引用落空
- **位置**：`agent-runtime/tidal_runtime/step_handlers/fetch_context.py:107-110`（只产出 `ctx_bundle/ref_manifest`）；
  `platform/services/runner/workflow_engine.py:352-357`（只记录 handler 实际 outputs，不校验/补全 `step.outputs`）。
- **触发**：`US-301.yaml:89-100` s1 声明 `workdir`，handler 不产生；s2 用 `s1.workdir` → 引擎解析失败保留字面量；
  `MisraCheckPatch`（`mfg/handlers/software.py:42`）把 `"s1.workdir"` 当 dict → `{}`，随后伪造“manual review required”结论。
- **实测**：264 个共享步骤声明了 handler 永不产生的输出；164 处下游引用指向这些不存在输出（脚本核验）。
- **影响**：工作流“成功”但结果为空/伪造；与“每故事端到端可执行”验收相反。FakeEngine 按 `step.outputs` 伪造值
  （`agent-runtime/tests/test_mfg_workflows.py:796-840`）正是掩盖点。
- **修复**：定义改为引用真实输出（`s1.ctx_bundle`），或为 fetch_context 增加按声明 outputs 提取/命名的能力；
  引擎在步骤完成时校验声明 outputs 齐全，缺失即 FATAL；用真实 handler 跑全量回归。

### P1-4 共享 handler 必填输入缺失，多个工作流必然 FATAL
- **位置/统计**（脚本核验 135 定义）：
  - `llm_infer` 24 步无 `prompt/messages`（如 US-403 s3、US-407 s4）→ `llm_infer.py:72-90` FATAL；
  - `data_query` 3 步只给 `dataset/readonly/ttl`（US-311/344/346 s2）→ `data_query.py:42-44` FATAL；
  - `mcp_call` 2 步缺 `server/tool`（US-405 s1、US-410 s4）→ `mcp_call.py:28-31` FATAL；
  - `git_clone` 1 步缺 `repo`（US-420 s1 用 `rtl_repo`）→ `git_clone.py:137-146` FATAL；
  - 原生 `code_run` 8 步无 `command`（US-315 s2 只有 `image/note` 等）→ `code_run.py:121-130` FATAL。
- **附加**：`build_handlers()`（`step_handlers/__init__.py:86-101`）未注入 data_query/file_sync/git_push adapter，
  这些 handler 在组合根直接 FATAL。
- **影响**：至少 38 个步骤确定失败，分布在 20+ 工作流。
- **修复**：定义补齐必填输入；`llm_infer` 支持把 `artifacts/上游输出` 拼接成 prompt；生产组合根注入所有 adapter；
  Registry 加载期用 handler 元数据（required inputs）做静态校验。

### P1-5 检查点/恢复协议与运行时存储不兼容，resume 实际永不发生
- **位置**：`platform/services/runner/workflow_engine.py:504-518`（要求 `store.put(task_id, step, bytes)`）、
  `:523`（读 `task.checkpoint_uri`）；实际运行时 `CheckpointManager` 只有 `save/load_latest`
  （`agent-runtime/tidal_runtime/clients/checkpoints.py:70,96`）；`TaskView` 无 `checkpoint_uri`
  （`agent-runtime/tidal_runtime/task.py:42-56`）。
- **触发**：把引擎接到 agent-runtime 并把 `ctx.checkpoints` 作为 store → `AttributeError`；即便换 store，
  `getattr(task,"checkpoint_uri")` 恒 None → 永远重新开始。
- **影响**：逐步骤检查点与断点续跑（spec 13 §3 核心）失效；产生重复副作用。
- **修复**：为 engine 提供 `CheckpointStore` 适配器（put/get ↔ CheckpointManager.save/load_latest + URI 映射）；
  `TaskView` 暴露 checkpoint_uri，或在引擎侧保存并回写 Task/metadata。

### P1-6 drain exit75 无法恢复：运行时心跳从不把 checkpoint URI 上报给 runner
- **位置**：`agent-runtime/tidal_runtime/clients/heartbeat.py:75-84`（payload 无 checkpoint_uri）；
  `platform/services/runner/models.py:13-22`（HeartbeatIn 无该字段）、`models.py:132-140`（`with_checkpoint` 无调用方）；
  `platform/services/runner/reconciler.py:209`、`platform/services/runner/decisions.py:50-52`（`has_checkpoint` 只看 meta/task.checkpoint_uri）。
- **触发**：任务收到 SIGTERM/抢占，agent 已写 checkpoint 退出 75。runner 因 `checkpoint_uri=None` 判定
  `checkpoint_missing` → FAILED，而不是 `CHECKPOINTED→PREEMPTED→QUEUED`。
- **影响**：drain/抢占恢复协议整体失效；checkpoint 白写，任务失败。
- **修复**：心跳（或 checkpoint 写入后的专用上报）携带 checkpoint_uri/step，runner metadata 持久化；
  `decide_terminal` 以 `checkpoint_step>0` 或 URI 判定；补 exit75 → QUEUED 的集成测试。

### P1-7 大型科技制造企业 的裸 `git_push`/`file_sync` 分发声明被丢弃：20 个工作流永不推送/同步
- **位置**：`agent-runtime/tidal_runtime/workflow_registry.py:355-360`（裸 kind 只进 `distribution_kinds`，不进 `distribution`）；
  `platform/services/runner/workflow_engine.py:573-577`（`workflow.distribution` 为空则不分发）。
- **触发**：US-407/412/416/419/422/426/430/432 的 `distribution: [console, git_push]`；8 个 git_push 被丢；
  另有 12 个 大型科技制造企业 裸 `file_sync` 同样被丢。
- **影响**：工作流声明“结果回推 Git / 同步文件”，实际只执行 console；用户以为已分发。
- **修复**：`_normalise_distribution` 保留“待提交补齐”的裸 kind，提交时用任务参数补全；或引擎对这种 target 显式失败并告警。

### P1-8 引擎在任务仍 RUNNING 时触发分发，distributor 必然 Conflict；分发失败仍报成功
- **位置**：`platform/services/runner/workflow_engine.py:436-443`（完成即 `_distribute`，位于沙箱内、任务终态之前）；
  `platform/services/distributor/executor.py:105-107,136`（`not task.is_terminal` → Conflict）；
  `workflow_engine.py:579-618`（plan/execute 异常只记 audit，不改变任务结果）。
- **影响**：接入后所有 git_push/file_sync/webhook 分发都失败；引擎仍 `notify("task.succeeded")`，用户看到成功，
  产物未交付（数据/交付语义错误）。
- **修复**：分发必须由 runner 在 Job 成功、result_uri 落库后触发（复用现有 `DistributorService`）；
  引擎只做产物登记；分发失败应改变任务/审核状态并可重试。

### P1-9 引擎“完成即自动分发”违背产品决策 Q4/Q14（采纳后分发），且审核工作台后端缺失
- **位置**：`platform/services/runner/workflow_engine.py:436-443`；
  `plans/specs/14-product-decisions.md` Q4（代码 MR-only，approve 后仍人工 merge）、Q14（文件类采纳后同步）；
  仓库无 `routers/review*.py` / review 队列 API（`platform/services/apiserver/routers/` 无 review 路由）。
- **影响**：产物未经用户审核即推送/同步，与“用户自主审核→采纳→分发”核心循环冲突；同时 P0 的“采纳”入口不存在。
- **修复**：引擎终态只产出待审产物；分发由 review approve 动作触发（代码 MR-only，文件自动同步）。

### P1-10 L3/L4 产物分类默认 L2，下载控制形同虚设
- **位置**：`agent-runtime/tidal_runtime/step_handlers/artifact_collect.py:42-45`（`classification` 缺省取
  `context_value(...,"L2")`，而引擎从不注入 workflow.clearance）；`artifact_collect.py:53,124-133`
  （`_write_manifest` 忽略含 classification/downloadable 的 manifest，ArtifactStore 写出的 manifest 无密级）；
  `platform/services/runner/artifacts.py:33-40`（ArtifactManifest 无 classification）；
  `platform/services/apiserver/services/task_inspection.py:234-258`（签名下载不校验密级/可下载性）。
- **触发**：135 个 artifact_collect 步骤中仅 2 个提及 classification；63 个 L3 + 12 个 L4 工作流均按 L2 生成 manifest。
- **影响**：L3/L4 产物被标记 `downloadable=true`，用户可通过 `/tasks/{id}/artifacts/sign` 获取，违反“L3/L4 默认不可下载”。
- **修复**：引擎把 workflow.clearance 注入 artifact_collect；manifest 持久化 classification/downloadable；
  下载/签名 API 读取 manifest 并对 L3/L4 强制审批或拒绝。

### P1-11 DLP 未接入共享产物收集；HTTPS 隧道绕过内容检查
- **位置**：`agent-runtime/tidal_runtime/step_handlers/__init__.py:100`（`ArtifactCollectHandler()` 不传 `dlp_scan`）；
  `artifact_collect.py:29-30,92-93`（无 scanner 时跳过 DLP）；`platform/services/egressgateway/proxy.py:300-343`
  （CONNECT 直接隧道，无法 DLP）。
- **影响**：L3/L4 产物与 HTTPS 出域内容均无 DLP 拦截；“DLP 命中阻断整步”只在测试注入时成立。
- **修复**：生产组合根注入 egress DLP scanner；CONNECT 场景要求 SNI 白名单 + 出口审计，或对敏感级别禁用裸 CONNECT。

### P1-12 PEP-4 与 policy obligations 未作用于工作流数据路径
- **位置**：`platform/services/policy/peps.py:196-227`（`decide_data_read` 全仓无调用）；
  `platform/services/policy/pdp.py:243-270`（产出 `runtime_class:gvisor`、`node_pool:l4`、`mask_columns`、
  `dlp:scan` 等 obligations）；`platform/services/runner/launcher.py:169-199` 仅用 `allowed`，忽略 obligations；
  `agent-runtime/tidal_runtime/step_handlers/data_query.py:61-67`（mask_columns 只来自工作流输入）。
- **影响**：PDP 明示的隔离/脱敏/DLP 义务无人执行；data_query 结果脱敏不可被策略强制。
- **修复**：launcher 消费 obligations（gvisor/L4 node pool）；data_query 调用 DataReadGateway/PEP-4；
  任务参数不可覆盖 mask 列。

### P1-13 大型科技制造企业 93 个领域 handler 是确定性“合成数据”实现，门禁基于伪指标
- **位置**：`agent-runtime/domain_handlers/rnd/helpers.py:113-121`（`stable_int/stable_unit` 用哈希生成数值）；
  `rnd/handlers/algorithm.py:29-48`（`ModelEval` 用 `stable_unit` 生成 mAP/recall 等）；
  全目录 34 处 `stable_unit/stable_int`，0 处 `ctx.mcp`/`ctx.llm` 调用。
- **触发**：US-401/402/… 的评测、回归门禁、簇分析全部走合成值；`AggregateEval`（algorithm.py:50-90）据此判 PASS/BLOCKED。
- **影响**：生产会在“哈希随机”指标上做放行/阻断决策，属于结果造假（非真实推理/回放）。大型科技制造企业 handler 至少有真实 MCP/LLM 富化（92 处）。
- **修复**：为 大型科技制造企业 handler 注入真实域端 adapter（模型评测/回放/数据平台）；无法真实执行时显式返回 SKIPPED/需人工，
  禁止用合成值驱动门禁；测试与生产实现分离。

### P1-14 L4 隔离/专有节点池未实现
- **位置**：`platform/services/runner/renders/tenant.py`（仅普通租户 namespace，无 zone/classified 池）；
  `platform/services/runner/namespace_pool.py` 无 L4 选择；`agent-runtime/workflows/rnd/US-465.yaml:118`
  声明“仅 classified=true 节点池；无公网；镜像/存储/KMS/审计独立”，代码无对应实现。
- **影响**：L4 工作流（12 个）若运行，与普通 L2 共用节点/网络/存储，违反 Q8/10-enterprise §L4 隔离。
- **修复**：按 `Task.zone/level` 选择隔离 namespace/node pool/网络策略/独立对象存储前缀；L4 未配置时启动即拒绝（当前 Q8 可先禁止 L4 运行）。

### P1-15 `git_push` 的 HTTP adapter 完全忽略 patch 与 target
- **位置**：`agent-runtime/tidal_runtime/step_handlers/git_push.py:43-58`（POST `/internal/v1/distribute/{task.id}`，
  不发送 `target`/`patch`，只挑第一个 git_push record 返回）。
- **触发**：任何使用 `git_push` step 的工作流（虽然当前 0 个 step，但 adapter 是唯一实现）。
- **影响**：步骤声称“推送 patch”，实际只触发任务的整体分发；计算的 `patch` 丢失，且返回 record 可能不是本次 target。
- **修复**：adapter 契约必须提交 target+patch（或改为只允许 distributor 分发，删除该 step）；校验返回 record 的 target 一致。

---

## P2 — 边界 / 竞态 / 配置降级

### P2-1 并行波次的部分结果在 drain/失败时被丢弃，恢复后重复副作用
- **位置**：`platform/services/runner/workflow_engine.py:346-415`。
- **触发**：一波 4 个并行步骤，其中 1 个返回 PREEMPTED 或 FATAL；其余已成功执行（可能已 git_push/notify）的结果在
  raise 前未写 checkpoint，状态仍 pending，恢复后重跑。
- **修复**：按结果逐个持久化成功步骤（不等整波），或对非幂等步骤禁止并行。

### P2-2 token 计量双计
- **位置**：`agent-runtime/tidal_runtime/step_handlers/llm_infer.py:42`（handler 调 `ctx.record_usage`）
  + `platform/services/runner/workflow_engine.py:461-462`（引擎再次记录 `result.tokens_used`）。
- **影响**：showback/settlement token 翻倍。
- **修复**：只保留引擎侧统一计量，或 handler 不直接记录。

### P2-3 Registry 静默丢弃未知 YAML 键并按“上一步”自动补依赖
- **位置**：`agent-runtime/tidal_runtime/workflow_registry.py:248`（只保留 `WORKFLOW_KEYS`）、`:298-320`
  （只保留 `STEP_KEYS`；缺 `needs` 时自动串行）。
- **触发**：字段拼写错误（`disribution`、`depend_on`）被静默忽略；本意并行的步骤因缺 `needs` 被强制串行。
- **修复**：加载期对未知键报错；自动串行改为显式 `linear: true` 或仅对 大型科技制造企业 风格启用。

### P2-4 声明式 params_schema 校验弱于 13b/大型科技制造企业 自身校验
- **位置**：`platform/tidal/workflow.py:522-590`（不校验列表 `min/max`、不校验 `list[Enum]` 项、`enum` 无 `values` 时任意值通过）。
- **影响**：US-401 `candidate_refs max 16` 等限制在共享 Registry 路径失效（大型科技制造企业 专用 `params.py` 才有）。
- **修复**：统一使用 13b params 校验器或补全 `_check_param`。

### P2-5 `code_run` 在缺少 ctx.workspace 时可逃逸 cwd 限制；超时只杀父进程
- **位置**：`agent-runtime/tidal_runtime/step_handlers/code_run.py:88-91,135-149`；
  引擎 `WorkflowContext` 无 `workspace` 字段（`workflow_engine.py:96-120`）。
- **触发**：引擎上下文下 `cwd:"/etc"` → root 为 None → 直接返回 `/etc`；`timeout` kill 不杀子进程组。
- **修复**：WorkflowContext 注入 workspace；无 root 时拒绝绝对路径；使用 `start_new_session` + `killpg`。

### P2-6 `fetch_context` 忽略 optional 语义
- **位置**：`fetch_context.py:83-87,111-112`。
- **触发**：`optional:true` 的 MCP 引用连接器故障且无快照时仍返回 RETRYABLE；FatalError 直接上抛。
- **影响**：一个可选上下文源拖垮整步/整工作流。
- **修复**：optional 引用失败记 degraded 并继续，仅非 optional 失败。

### P2-7 健康/主权状态硬编码 negative_dns 通过
- **位置**：`platform/services/wiring/enterprise.py:98-107`（`negative_dns: {"passed": True, "resolved": []}`）。
- **影响**：未运行 `guard_startup`/负向 DNS 探测却对外宣称通过，掩盖 egress 配置错误。
- **修复**：启动时真实执行并缓存结果，失败则 not_ready/启动失败。

### P2-8 KMS 未配置时静默生成进程内随机密钥
- **位置**：`platform/tidal/adapters/kms.py:548-560`；`platform/services/wiring/enterprise.py:67-83`。
- **影响**：审计锚签名密钥每次重启变化，历史锚无法验证；仅 warning，生产可静默降级。
- **修复**：生产强制 `TIDAL_KMS_REQUIRE_EXTERNAL`/vault，未配置即启动失败。

### P2-9 egress proxy 信任调用方自报身份与 data_level
- **位置**：`platform/services/egressgateway/proxy.py:157-180`（Basic/明文头 `uid:tenant:data_level`，无签名）。
- **影响**：能连到代理的同 BU Pod 可冒充任意 uid/tenant，或声明 L1 绕过 airgap_c 的 L1-only 代理策略；仅靠 NetworkPolicy 限制可达性。
- **修复**：使用 runner 注入的短期签名 token（mTLS/JWT）绑定任务身份；data_level 服务端查表。

### P2-10 跨域流动矩阵 `check_flow` 未被任何路径使用
- **位置**：`platform/tidal/sovereignty.py:309-416`（定义），全仓无调用；分发仅走 PEP-D。
- **影响**：Z0-Z4/BU 间流动的默认拒绝矩阵未在分发/egress 生效。
- **修复**：在 distributor/egress 决策中调用 `check_flow`，或删除重复逻辑避免误导。

### P2-11 审计写失败被吞；锚校验不校验 prev_root 链
- **位置**：`platform/services/runner/workflow_engine.py:676-679`（audit 异常仅 warning）；
  `platform/services/apiserver/audit_anchor.py:534-597`（verify_entries 不核对 `anchor.prev_root` 与前一日锚）。
- **影响**：审计 WORM 可在“审计服务故障”时缺失关键事件；跨日锚链篡改不可发现。
- **修复**：安全关键事件审计 fail-closed；verify 时拉取前一日锚校验 prev_root。

### P2-12 `artifact_collect` 对非法 size 抛 ValueError → 被当作 retryable 无限重试
- **位置**：`agent-runtime/tidal_runtime/step_handlers/artifact_collect.py:98-111`（`int(candidate.get("size",0))`）。
- **触发**：上游产出 `size:"N/A"` 等非数字。
- **修复**：解析失败按 FATAL（数据错误不可重试）。

### P2-13 `data_query` 的 LIMIT 注入使用子串判断
- **位置**：`agent-runtime/tidal_runtime/step_handlers/data_query.py:85-89`。
- **触发**：列名/字符串含 `limit`，或子查询已有 LIMIT → 外层不加限；依赖 Python 侧 max_rows 截断，DB 可能先返回巨量行。
- **修复**：用 SQL 解析器（或保守要求工作流显式 limit）；对无 LIMIT 的 SELECT 外层包裹子查询加限。

### P2-14 出口管制/制裁清单硬编码、无版本刷新
- **位置**：`agent-runtime/domain_handlers/mfg/handlers/security_audit.py:27-28,37-46`。
- **影响**：ECCN/制裁国家清单与法规版本脱钩，`sanctions_list_version` 等参数未真正消费；合规结论可能过期。
- **修复**：清单改为受控配置/签名数据包并记录版本，输出中带上版本与生效时间。

### P2-15 策略客户端缺失时多处 fail-open；三套 Registry 规则分叉
- **位置**：`platform/services/apiserver/authz_dep.py:63-64`（无 client 则跳过 PEP-1）；
  `platform/services/runner/launcher.py:163-165`（`_policy is None` 直接放行）；
  `agent-runtime/domain_handlers/rnd/registry.py`、`mfg/contracts.py`、`tidal_runtime/workflow_registry.py` 三套校验规则不一致
  （大型科技制造企业 强制 artifact_collect+notify，共享 Registry 不强制）。
- **影响**：装配遗漏即静默关闭 ABAC；不同入口对同一 YAML 的合法性判断不同。
- **修复**：生产装配缺少 policy client 时启动失败；保留一个 Registry 作为唯一校验源，其余删除或转 adapter。

---

## P3 — 一致性 / 可维护性

1. **重复通知**：引擎在完成时发 `task.succeeded`（`workflow_engine.py:439-442`），notify 步骤（125 个）再发一次；
   建议只保留一步。
2. **带点产物名无法被引用**：`resolve_step_inputs` 用 `.` 分割路径（`workflow_engine.py:215-224`），
   `s2.pfmea.json` 被拆成 `pfmea`/`json` 而失败（US-309 s3）；建议改用 `step#output` 或先按最长前缀匹配。
3. **doc_transform 字符串 source 被当正文**：`doc_transform.py:92-99` 把 `s3://...` 字符串当文本内容而非 URI，
   容易把引用写成产物正文。
4. **分发后的 artifacts 未回写 checkpoint**：`workflow_engine.py:618` 之后不再 `_save`，恢复时看不到分发结果。
5. **SKIPPED 视为成功终态**：`WorkflowRun.is_complete`（`workflow.py:446-449`）把 skipped 与 done 同等看待，
   handler 可跳过关键门禁而工作流仍判成功。
6. **`ExportControlReview._deemed` 的 `rule` 变量未使用**（`security_audit.py:102`），配置项无效。
7. **Registry 自动串行 + 静默丢键** 的日志/文档缺失（同 P2-3），建议至少 warn 并记录被丢弃的键。

---

## 验证说明

- **测试**：`platform/tests/unit/workflow` 272 通过；`agent-runtime/tests/test_step_handlers.py` 61 通过；
  `agent-runtime/tests/test_rnd_workflows.py` 272 通过。但这些测试用 MemoryStore/FakeEngine/stub 共享步骤，
  **没有**用真实 12 个共享 handler 跑 135 定义，故未覆盖 P0-2/P1-1/2/3/4。
- **加载验证**：用共享 `WorkflowRegistry.load(domain_handlers=147 names)` 成功加载 135 条、DAG/无环/schema/handler 存在均通过；
  说明“加载校验”本身可用，问题在运行期契约与接入。
- **安全核查**：PEP-1/2/3/D 有真实调用点（submit/launcher/mcpgateway/distributor）；PEP-4 仅 usage 导出使用；
  obligations 无消费者；egress 默认拒绝与审计 fail-closed 实现正确；WORM 触发器与 Merkle 域分离正确。
- **未运行**：未在真实 K8s/对象存储上执行；L4/gVisor/egress 结论基于渲染函数与分类函数静态追踪。

## 做得好的地方

- `tidal/workflow.py` 全部 frozen 模型 + Kahn 确定性拓扑 + 加载期环/重复 ID/未知依赖校验，基础扎实。
- 检查点 payload 带 `workflow_id/version/params_hash` 并在恢复时严格比对，避免跨版本/跨参数误恢复。
- `fetch_context`/`git_clone`/`code_run`/`file_sync`/`approval_gate` 均做了输入白名单、路径穿越、凭据嵌入、secret 输入拒绝等边界防护。
- egress：default-deny、DNS 双解析防 TOCTOU、metadata/control-plane 显式拒绝、审计写失败即 deny，实现质量高。
- WORM/S3 Object Lock：主从双写、内容摘要不一致即 WormViolation，锚点先落 WORM 再入索引，语义正确。
- Merkle 使用 BLAKE2s + 域分离 + 有序父节点，proof/odd-node 逻辑经核对正确。
- PEP-1/2/3/D 在 apiserver/launcher/mcpgateway/distributor 均有真实调用点，且策略 deny 有审计。

## 建议修复顺序

1. **先接 P0-1**（不含它其余均为潜在问题），同时补“真实 handler × 135 定义”的 CI。
2. 接入当天立即修 P0-2/P0-5（否则 66+125 步骤必失败）。
3. 安全线并行：P0-3（gVisor）、P0-4/P0-7（分级与 L4 导出）、P0-6（审批持久化与强校验）。
4. 再修 P1-1/2/3/4（契约）与 P1-5/6（恢复），最后处理分发顺序 P1-7/8/9 与产物分级 P1-10/11。