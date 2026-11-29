# TidalAgent 迭代 8 独立复评（6 项生产 P0 闭合确认）

> 评审角色：独立成熟度评审专家（fresh eyes，非实现方；不沿用提交信息或实现方自评口径）
> 评审日期：2026-11-24 ｜ 代码基线：`4d3b01a feat: close 6 production P0s - image workflow pkg + distributor + subscription UI + template/MR/diff/approval`（工作树干净）
> 评分基准：`plans/MATURITY.md`（10 维 / 权重 100，停止条件 ≥95，反 inflate 规则）
> 对比基准：iter7 = 94.5（6 项生产 P0 未闭合），iter6 = 95.06
> **本轮结论：整体 94.70 / 100，未达到 ≥95 停止条件。** 任务指定的 6 项 P0 中 **5 项在生产装配与 HTTP 行为层面真实闭合**；**P0-1 仅部分闭合**——控制面镜像（`deploy/docker/Dockerfile`）正确包含工作流包，但 **沙箱执行镜像 `agent-runtime/Dockerfile` 的构建期断言写错（`glob` 应为 `rglob`），以当前 150 个定义的实际 wheel 布局计算，镜像构建必然失败**。这是可在本机复现的构建阻塞，不是文档瑕疵。价值主链在进程内真实 app/引擎/handler 下端到端可执行，`agent-runtime` 沙箱镜像不可构建使"生产可执行"仍差最后一步。

---

## 0. 评审方法与取证边界（反 inflate）

本轮不接受提交信息、文档自述或"测试文件存在"作为能力证据。每个给分落到三类之一：**本轮亲自执行的命令输出、可定位的代码路径、可复现的行为/端点断言**。对"部署后才能成立"的能力，逐项核对镜像 Dockerfile、Helm 渲染结果与服务间网络/凭据；对未实跑的项（真实 10k、真实 K8s 部署、云端 CI、覆盖率复测、Docker 镜像构建）明确标注，不据此上调。**特别地，本轮对 agent-runtime 镜像的构建期断言做了真实 wheel 复现，发现了提交测试未覆盖的构建阻塞。**

### 0.1 本轮亲自复跑的命令与结果

| 项 | 命令 | 结果 |
|---|---|---|
| 平台默认全量（第一次） | `cd platform && .venv/bin/python -m pytest tests -p no:warnings` | 退出码 0；3546 收集，**0 failed**（`-q` 叠加导致摘要行被抑制） |
| 平台默认全量（第二次，取摘要） | `pytest tests -p no:warnings -o addopts="" -q` | **3500 passed, 46 skipped, 0 failed**（133.28s） |
| 真实 PG/Redis · integration 目录 | `TIDAL_TEST_PG_DSN=postgresql+asyncpg://postgres:tidal@localhost:55432/tidal_iter8 TIDAL_TEST_REDIS_URL=redis://localhost:56379/1 pytest tests/integration -o addopts="" -q` | **67 passed, 1 skipped, 0 failed**（64.67s） |
| 真实 PG/Redis · integration 标记 | `pytest tests -m integration -o addopts="" -q`（同上 DSN） | **40 passed, 1 skipped, 3505 deselected**（48.17s） |
| agent-runtime 全量 | `PYTHONPATH=platform:. pytest agent-runtime/tests -q` | **942 passed, 1 skipped, 0 failed**（37.76s） |
| 代表性价值链 e2e | workflow submit/production e2e + `test_iter7_p0.py` + `test_iter7_p0_runner.py` | **28 passed**（12.86s） |
| 审批/工作流契约定向 | `test_approval_http_store.py` + `test_workflow_contract_fixes.py` | **44 passed**（3.31s） |
| 部署测试 | `HELM_BIN=/tmp/helm-dl/darwin-amd64/helm pytest deploy/tests -q` | **229 passed, 8 skipped, 0 failed**（33.49s） |
| 控制台测试 | `cd console && npm test` | **42 files / 243 tests passed**（446.78s） |
| 控制台构建 | `cd console && npm run build` | **exit 0**，`tsc -b && vite build`，`✓ built in 18.48s` |
| ruff | `platform/.venv/bin/ruff check .`（platform）与 agent-runtime | **All checks passed**（ruff 0.17.6，两处均绿） |
| Helm lint | `helm lint deploy/helm/tidal-agent` | **1 chart linted, 0 failed** |
| Helm render | `helm template tidal deploy/helm/tidal-agent` | exit 0，93 个 `---` 文档分隔、**10 个 Deployment**（含 `tidal-distributor`）、`TIDAL_WORKFLOW_DIR=/app/workflows` |
| Alembic | `.venv/bin/python -m alembic heads` | 单一 head `0016_task_approvals` |
| 目录 | `get_workflow_catalog()` | **150 条**（149 个 YAML + code-review 楔子），14 个周期预设**全部存在**且 task_type 匹配 |
| **agent-runtime wheel 复现** | `pip wheel agent-runtime` → 解包统计 `tidal_runtime/workflows` | **根层 15 个 `*.yaml`，递归 150 个**；原样执行 Dockerfile 断言 → **AssertionError**（详见 §1 P0-1） |

### 0.2 与声称口径的差异

- 提交信息称 "full 3501/0"；本轮实测 **3500 passed + 46 skipped = 3546**，差 1 例为环境相关 skip（与 iter7 的 3483/45、iter6 的 3130/39 同类），**0 failed 成立**。
- 未构建 Docker 镜像、未在真实 K8s 集群部署本提交、未复测覆盖率、未在 GitHub 云端跑 CI、promtool 本地缺失（deploy 8 例 skip）。这些不作为给分证据；但**对镜像断言的 wheel 复现**是确定性的，不依赖网络。
- 真实 PG 使用本机 `tidal-pg` 容器（localhost:55432）与 `tidal-redis`，不是新起的生产集群。

---

## 1. 六项 P0 闭合核实（逐项，非声称）

> 说明：iter7 §5 将审批门标为 P1，本轮任务口径将其纳入 6 项 P0；以下按本轮任务口径逐项核实。判定标准是"生产部署装配 + 可复现行为"，不是"存在函数/测试"。

### P0-1 生产镜像 / Helm 含工作流包 + distributor —— ❌ 部分闭合（沙箱镜像构建失败）

**已成立的部分：**
- 控制面镜像 `deploy/docker/Dockerfile` 在基础层 `COPY agent-runtime/workflows /app/workflows`，构建期断言使用 **`rglob('*.yaml') >= 149`**（正确，递归统计），并 `pip install --no-deps /tmp/agent-runtime` 安装 `tidal_runtime`/`domain_handlers`。该断言按 150 个定义可通过。
- `agent-runtime/pyproject.toml` 的 `force-include: "workflows" = "tidal_runtime/workflows"` 确实把工作流打进 wheel；本轮构建 wheel 后解包确认 `tidal_runtime/workflows` **递归 150 个 YAML**，`mfg/`、`rnd/` 子目录与根层 14 个周期定义均在内。
- Helm：`configmap-platform.yaml` 设 `TIDAL_WORKFLOW_DIR=/app/workflows`、`TIDAL_RUNNER_WORKFLOW_ROOT=/app/workflows`、`TIDAL_DISTRIBUTOR_URL=http://tidal-distributor.<ns>.svc:8006`；`deployment-distributor.yaml` 部署 `python -m services.distributor.main`，values 中 `distributor.enabled=true`、replicas=1、emptyDir 状态卷、`TIDAL_DISTRIBUTOR_SERVICE_TOKEN` secretKeyRef；service-platform、NetworkPolicy（8006）、ServiceAccount/RBAC 均已补齐。apiserver 渲染结果含 `TIDAL_DISTRIBUTOR_URL` 与 token。
- 启动 fail-closed：`app.py` lifespan 在 `settings.workflow_dir` 显式配置但目录为空时抛 `RuntimeError`。
- 验证：`deploy/tests` 229 通过；`helm lint` 0 failed；渲染确认 10 个 Deployment 与 workflow 目录变量。

**未成立的部分（本轮关键发现，P0 级）：**
- `agent-runtime/Dockerfile:44-49` 的构建期断言写的是：
  ```python
  root = pathlib.Path(tidal_runtime.__file__).parent / 'workflows'
  assert len(list(root.glob('*.yaml'))) >= 149, root
  ```
  wheel 内 `workflows` 保留了 `mfg/`、`rnd/` 子目录，**`glob('*.yaml')` 只匹配根层 15 个文件**，永远小于 149。本轮实际执行：
  ```
  glob root: 15
  rglob:     150
  assertion FAIL: /tmp/arwheel/tidal_runtime/workflows
  ```
- 后果：CI 的 `build-agent-runtime` 作业（`.github/workflows/ci.yml:179-196`，`file: agent-runtime/Dockerfile`）会失败；生产沙箱 Job 使用的正是 `tidal-agent/agent-runtime` 镜像（`services/runner/renders/job.py:255-256`，`values.yaml:161-165`），因此**工作流在真实 Job 中的执行路径被阻断**。
- 为什么测试没拦住：`deploy/tests/test_helm_chart.py:501-527` 只断言 Dockerfile 文本包含 `COPY agent-runtime/workflows` 与 `tidal_runtime.__file__`，**没有断言 `glob`/`rglob` 语义，也没有真正构建镜像**。这是典型的"测试守护了字符串而非行为"。
- 修复：`glob` → `rglob`（一行）；随后必须实跑 `docker build -f agent-runtime/Dockerfile .` 或 CI 的 `build-agent-runtime` 作业确认，而不是再靠文本断言。
- **附带（P2，dev-only）**：`deploy/compose/docker-compose.yml` 仍以 `../../platform:/app` 覆盖镜像内 `/app/workflows`，且 compose 未设 `TIDAL_WORKFLOW_DIR`；容器内 catalog 会为空，`docker compose` 开发栈仍不能提交工作流。生产 Helm 不受影响。

### P0-2 订阅路由挂载 + UI —— ✅ 闭合；自动调度默认未接线（P1 残留）

- 路由：`app.py:323-324` 挂载 `subscription.router`（prefix `/api/v1`）与 `internal_router`；提供 create/list/get/patch/delete/trigger/presets/trigger-due。
- 可运行性：新增 14 个周期 WorkflowDef（`US-210/213/214/217/231/235/238/242/244/246/247/249/252/254`），目录 150 条，`PERIODIC_STORY_PRESETS` 14/14 存在且 `validate_submission` 通过；`SubscriptionService` 注入 `workflow_exists=catalog.has`，创建/更新时对未知 workflow 返回 400（fail-closed），并按 catalog 派生 task_type。
- UI：`console/src/pages/SubscriptionsPage.tsx`（CRUD、预设自动填充、立即触发、cron/时区/params），`router.tsx` 与 `SideNav.tsx` 已挂载；`console/tests/iter7P0.test.tsx` 覆盖列表/触发/预设填充。
- 行为验证：`test_subscription_rejects_unknown_workflow_and_triggers_preset` 实测 US-999 → 400、US-210 创建 201、trigger 202 且任务 params 含 `workflow_id=US-210`；28 项价值链套件全绿。
- **残留（P1）**：`_subscription_tick_seconds()` 读 `TIDAL_SUBSCRIPTION_TICK_S`，缺省 0 即禁用；全仓 `deploy/` 无 `TIDAL_SUBSCRIPTION_TICK_S`、也无调用 `/internal/v1/subscriptions/trigger-due` 的 CronJob。因此 Helm 默认部署下订阅**不会按 cron 自动触发**，只能手工"立即触发"。这直接影响 US-210/US-246 的 P0 验收句"按周自动生成"。代码内 ticker 与 CAS 并发领取已具备，补一个 Helm 环境变量或 CronJob 即可。

### P0-3 模板分发 201 —— ✅ 闭合

- `TemplateService` 新增 `_ENVELOPE_PARAM_FIELDS={distribution, context_refs, mcp_tools, adoption_distribution}`：先用模板 schema 只校验业务字段，再把 envelope 并回 `params` 交给 `TaskCreateAdapter`（由类型化模型校验 `DistributionTarget`）。
- 行为验证：`test_template_submission_accepts_distribution_envelope` 以 `prd-structure` 模板提交 `distribution:[{kind:file_sync,path_prefix:...}]` + `context_refs`，**实测 201**，任务 params 持久化保留 distribution/context_refs。iter7 的 F3 400 已消失。

### P0-4 legacy 参数保真 + 默认建 MR —— ✅ 闭合

- `adapt_task_params` 把适配前的业务字段快照到 `original_params`（`handler_contract.py`），不再被 runtime 形状覆盖；`ENVELOPE_PARAM_KEYS` 包含 `original_params`，沙箱 `_LEGACY_ENVELOPE_KEYS`（`agent-runtime/tidal_runtime/main.py`）在 `HandlerParams(extra="forbid")` 前剥离，不会污染 handler。
- 生产提交路径确认真实调用 `adapt_task_params`（`task_submit.py:501`），不是测试专用旁路。
- 采纳侧 `_param_sources/_first_value` 同时读 params 与 `original_params`，`_repo_coordinates` 可解析 `repo_url/git_host/repo_path/branch/ref`；`_diff_summary` 也回退到 `original_params.instruction`。
- 行为验证：`test_legacy_params_preserve_repo_coordinates_for_default_mr` 以 `repo_url=https://git.example.com/org/demo` 走 legacy code_dev，采纳 200 后持久化 distribution 出现 `git_push {host:git.example.com, repo:org/demo, create_mr:true}`；`adapted["original_params"]` 保留 repo_url/instruction。iter7 的 F4 已消失。

### P0-5 diff 生产者 + reviewer 详情 200 —— ✅ 闭合

- 生产者：`platform/services/runner/review_artifacts.py` 新增 `TaskArtifactCacheProducer`，在 runner 终态 hook（`wiring/production.py:469-484`）读取 `task.result_uri` 的 manifest，写 `task:artifacts:<task_id>`（与 apiserver `task_artifact_cache_prefix` 默认一致、同一 Redis URL），包含 diff/self_review/document_preview/artifacts 预览；失败只告警不回滚任务。
- 行为验证：`test_cache_producer_persists_manifest_diff_preview_and_self_review` 断言 diff_summary 来自 `fix.patch`、ai_self_review 来自 `summary.md`、document_preview 来自 `output.md`、3 个 artifact 行；FAILED 任务不写缓存。
- 详情授权：`TaskInspectionService._authorized_task` 在 owner/admin 路径失败后，按 `can_view_review`（同租户、owner 或指派 reviewer）放行，不再复用 owner-only 的 `TaskService._authorized_task`。
- 行为验证：`test_reviewer_can_open_high_clearance_review_detail` 以 reviewer 身份 `GET /api/v1/review/task-l3` **200**，body 含 `artifacts`/`steps`；owner 也 200。iter7 的 F1 404 与 F5 无生产者已消失。

### P0-6 审批签署 + 持久化 —— ✅ 闭合（有并发/审计语义残留）

- 模型与存储：`platform/tidal/task_approval.py`（TaskApproval/MemoryTaskApprovalStore/resolve_approval_approvers）、`tidal/adapters/pg_task_approval.py`（PG upsert/list）、Alembic `0016_task_approvals`（表+索引），单一 head。
- 控制面：`create_app` 在 `session_factory` 存在时注入 `PgTaskApprovalStore`（生产 main 传入 session_factory）；`routers/approvals.py` 挂载 `GET/POST /tasks/{id}/approvals[/approve|/reject]`，签名人必须是 listing 中的 approver（403 APPROVER_REQUIRED），每次签署/驳回写 audit。
- 沙箱：`ApprovalGateHandler` 绑定 task/tenant/owner 元数据，默认 TTL 从 300s 提升到 86400s，支持 `expires_in_s`；生产无 DB 凭据，改用 `HttpApprovalStore` 经 runner 的 `GET/PUT /internal/v1/tasks/{id}/approvals/{aid}`（task token 鉴权、tenant 校验、args_hash 重派保留已签）。
- 角色解析：runner 生产装配用 `PgOrgDirectory` 取 owner 组织成员，`resolve_approval_approvers` 把 `role:domain-owner`/`role:security-officer` 解析为不同活跃成员，排除 owner，不足 required 即失败（fail-closed）。
- UI：`TaskApprovals.tsx` 内联任务详情（签署/驳回/已签/非本人），`iter7P0.test.tsx` 覆盖。
- 行为验证：API 测试两级签署 pending→approved、owner 越权 403、驳回后不可再签；`test_runner_relays_approval_upsert_and_get_with_role_resolution` 验证 PUT 后 approvers=rev-resolved、跨任务 GET 403；`test_runner_preserves_signatures_when_gate_is_redispatched` 验证重派保留 approved_by；真实 PG `test_approval_survives_replica_boundary` 通过（writer/reader 两个 store 实例共享签名）。
- **残留**：①PG `upsert` 是整行替换的 read-modify-write，无 `SELECT FOR UPDATE`/CAS；两个审批人并发签署可能丢失一方签名（只会导致 gate 停住，不会绕过 required，故非安全绕过）；②`_role_member` 在无 title 匹配时回退到"该组织任意成员"，`security-officer` 可能落到普通工程师，治理语义偏弱；③沙箱步骤级审计仍未注入（iter6 P1-1/iter7 §5 #7，不属本轮 6 项）。

---

## 2. 十维评分表

| 维度 | 权重 | 本轮得分 | 加权 | iter7 | Δ | 一句话结论 |
|---|---:|---:|---:|---:|---:|---|
| D1 架构与设计 | 12 | 95% | 11.40 | 95 | 0 | 分层/契约/生产组合根正确；沙箱镜像构建守卫写错，装配未真正落地 |
| D2 核心功能 | 14 | 95% | 13.30 | 94 | +1 | 5 类断点闭合；生产沙箱镜像不可构建、周期订阅自动调度默认关、周期 DAG 为通用模板 |
| D3 规模与性能 | 10 | 90% | 9.00 | 90 | 0 | 真实 10k 仍未实跑，按用户裁定上限 90 |
| D4 安全与隔离 | 16 | 96% | 15.36 | 95 | +1 | 审批门可签/可持久化/角色解析；沙箱审计与并发签署仍弱 |
| D5 企业集成 | 12 | 95% | 11.40 | 95 | 0 | PLM/MES/QMS 只读适配器不变；其余连接器仍目录级 |
| D6 数据主权 | 8 | 96% | 7.68 | 96 | 0 | 默认 RPZ/egress/自检/气隙未变，无新增反证 |
| D7 可观测与运维 | 10 | 96% | 9.60 | 96 | 0 | 默认 CNPG/LGTM/AM 未变；无新增运维缺口 |
| D8 工程质量 | 10 | 94% | 9.40 | 96 | -2 | 五套件全绿；但构建期断言写错未被 229 项部署测试拦截 |
| D9 文档与 Spec | 4 | 93% | 3.72 | 93 | 0 | README/MATURITY/runbook 仍滞后，新增 secret 未文档化 |
| D10 分发与结算 | 4 | 96% | 3.84 | 94 | +2 | 生产 distributor + 回执 + legacy 默认 MR 闭合；计价仍静态 |
| **合计** | **100** |  | **94.70** | **94.52** | **+0.18** | **未达 ≥95 停止条件** |

加权核对：11.40+13.30+9.00+15.36+11.40+7.68+9.60+9.40+3.72+3.84 = **94.70**。

**评分说明**：本轮修复本身是高价值的（5 项 P0 真实闭合、价值主链进程内可执行、五套件全绿），但新引入的 `agent-runtime/Dockerfile` 断言缺陷使**生产执行镜像不可构建**，属于 P0 级回归，抵消了部分增益。若仅修 `glob`→`rglob` 并实跑镜像构建，D1/D8 可各回升 1–2 分，整体预计 **95.0–95.3**；在此之前不应宣布停止。

### 分维证据与扣分

**D1 95（0）**：单一 `params_schema` 契约、`tidal/clearance.py` 纯函数、生产组合根、目录为空 fail-closed、distributor 独立 HTTP 服务边界、审批共享存储抽象（Memory/PG）均是正确的分层。扣分项：`agent-runtime/Dockerfile` 的构建守卫把递归目录当根层目录，导致沙箱镜像构建失败（生产装配未真正落地）；`original_params` 与 runtime 形状并存是兼容 legacy 的务实补丁；沙箱步骤审计仍未注入；compose 绑定挂载覆盖镜像 bundle。

**D2 95（+1）**：150 条目录、135+14 条工作流可提交，代表性 大型科技制造企业 故事真实引擎执行并产出 artifact；模板分发、legacy MR、reviewer 详情、artifact 缓存、审批 UI 均已落地。扣分项：生产沙箱镜像因 P0-1 不可构建，真实 Job 路径被阻断；周期订阅默认不自动触发；14 个周期 YAML 是"llm_infer→artifact_collect→notify"的通用克隆，仅 prompt/task_type 不同，未实现 US-210/246 验收中的死链计数、环比、xlsx 等具体产物；56 条职能故事仍无 WorkflowDef；22 条裸 git_push/file_sync 需用户补 host/repo（设计使然）。

**D3 90（0）**：沿用 iter4 真实 3 节点 kind + Kueue 1000/600 Job 证据；本轮未复跑，真实 10k 未执行，按用户裁定上限 90。`scripts/production_10k_loadtest.sh` 与 22 项测试仍是"就绪"而非"实测"。

**D4 96（+1）**：密级下限、评审人分离、L3 禁自动 file_sync、L4 禁导出、审批门身份解析/签署/审计/PG 持久化均成立。扣分项：沙箱引擎未注入 audit sink，步骤级"读了哪些文件/调了哪个端点"仍不可查；四眼审批并发签署是整行 upsert，存在签名丢失窗口；无 title 匹配时角色回退任意成员；KVM/HSM 未验（沿用旧缺口，不重复扣）。

**D5 95（0）**：PLM/MES/QMS 三个真实只读适配器（凭据服务端注入、审计 fail-closed）仍在，OAuth2/SCIM Users/org_unit/Harbor 仍在。41 个连接器仍目录级、三适配器未与真实上游联调、SCIM Groups/Harbor 扫描未闭环。

**D6 96（0）**：默认 RPZ、egress 网关自检、模型网关主权自检、气隙 A/B/C 未变；本轮无新增反证，也未做零外连抓包。

**D7 96（0）**：默认 CNPG 3 副本/Pooler/备份、LGTM/Alertmanager、pgBouncer RTO/RPO 证据沿用；deploy 229 通过。CNPG operator 级 failover/PITR 未演练、Alertmanager/Grafana 不在 Helm、promtool 缺失。周期订阅无失败告警/调度探针，可运维性上仍是一个小洞。

**D8 94（-2）**：默认 3500/46/0、真实 PG integration 67/1/0（标记 40/1/0）、agent-runtime 942/1、deploy 229/8、console 42/243、ruff 两处全绿、单一 alembic head、Helm lint/render 绿；新增测试直接复现 iter7 的 F1–F5。扣分项：**部署测试只断言 Dockerfile 文本，未发现 `glob` 断言必然失败**；未在本轮真正构建镜像；覆盖率未复测；compose 回归无测试守护；审批并发无测试；CI 未在云端跑。

**D9 93（0）**：`README.md` 仍写"迭代 6 / 95.1 / 3138"，`MATURITY.md §三` 无 iter7/iter8 行，`plans/specs/07-runbook.md:549-589` 仍写"params 必须带 workflow_id"（实际要求顶层 `workflow_id`），`TIDAL_APPROVAL_STORE_PATH` 说明已过时；`deploy/README.md:56-58` 必需 secret 清单未含新增的 `distributor-service-token`。本轮未新增 ADR/runbook 小节。

**D10 96（+2）**：生产 distributor Deployment/Service/RBAC/NetworkPolicy/service-token、`RemoteDistributor` 内部 HTTP 调用、失败也落 `failed` 回执、legacy code_dev 默认 `git_push create_mr=true`、改后采纳被四个执行器消费、L3/L4 分级拦截均成立。扣分项：无云端 Git provider（GitHub/GitLab）HTTP 契约；计价仍静态；价值口径（hours_saved 计所有 SUCCEEDED、adoption_rate 分母为 adopted+rejected）未改，仍属 P1。

---

## 3. 价值循环端到端实证（本轮亲自运行）

本轮运行了 28 项代表性价值链用例（`test_workflow_submit_e2e.py`、`test_workflow_production_e2e.py`、`test_iter7_p0.py`、`test_iter7_p0_runner.py`）与 44 项 agent-runtime 定向用例，覆盖：

| 阶段 | 实证 | 判定 |
|---|---|---|
| 模板 + 分发 | `prd-structure` + `distribution/context_refs` → **201**，params 保留 envelope | ✅ 真实 HTTP 面 |
| 工作流提交 | US-301/US-401/US-405/US-333 等顶层 `workflow_id` → 201，schema/密级校验 | ✅ |
| 真实执行 | 真实 WorkflowHost catalog + DAG 引擎 + handler，步骤全完成、产出 manifest/artifact | ✅（MCP/LLM/对象存储为内存边界） |
| 审核队列/详情 | reviewer 队列可见，L3 `GET /review/{id}` **200**（含 artifacts/steps） | ✅ |
| 越权/采纳 | owner 采纳 L3 → 403；reviewer 采纳 → 200 | ✅ |
| 审核内容 | 终态 hook 将 manifest 的 diff/summary/preview 写入 `task:artifacts:` | ✅ 单元级实证 |
| 分发 | 生产 `RemoteDistributor` 调 `POST /internal/v1/distribute/{task}`，回执落 task | ✅ 单元级 + Helm 装配 |
| 审批 | 角色解析→签名→PG 跨实例可见→重派保留签名 | ✅ API/runner/PG 三层 |
| 订阅 | 未知 workflow 400；US-210 创建 201 → trigger 202 | ✅（自动 cron 未默认启用） |

结论：**"提交→执行→审核→采纳→分发→审批"主链在进程内真实组件下可用**；但**生产沙箱镜像当前不可构建**，因此"部署后真实可执行"尚未成立；"周期订阅自动跑"也缺默认调度接线。这两点是本轮未达 95 的直接原因。

---

## 4. 剩余缺口（按影响排序）

| # | 缺口 | 影响维度 | 证据 | 建议 | 优先级 |
|---:|---|---|---|---|---|
| 1 | **agent-runtime 镜像构建期断言必失败** | **D1/D2/D8** | `agent-runtime/Dockerfile:49` 用 `root.glob('*.yaml')`；wheel 根层 15、递归 150；实测 AssertionError；CI `build-agent-runtime` 会失败 | `glob`→`rglob`；实跑 `docker build -f agent-runtime/Dockerfile .` | **P0** |
| 2 | 周期订阅在 Helm 默认不自动触发 | D2/D7 | `_subscription_tick_seconds` 缺省 0；`deploy/` 无 `TIDAL_SUBSCRIPTION_TICK_S`、无 `trigger-due` CronJob | configmap 设 tick（如 30s）或加 CronJob；补失败告警 | **P1** |
| 3 | 14 个周期工作流是通用 LLM 克隆，未实现故事级验收 | D2 | `US-210/213/217/246` 仅 prompt/task_type 不同；US-210 要求死链数/锚点/环比，DAG 无对应步骤 | 按故事补 data_query/doc 步骤与结构化产物 | P1 |
| 4 | 沙箱步骤级审计仍未注入 | D4 | `workflow_host.py` 构造引擎未传 audit；iter6 P1-1 未闭合 | 注入审计 sink 或回传步骤审计 | P1 |
| 5 | 审批并发签署整行覆盖，可能丢签名 | D4 | `PgTaskApprovalStore.upsert` 无行锁/CAS；`TaskApprovalService.approve` read-modify-write | PG 侧 `SELECT FOR UPDATE` 或基于 approved_by 的 CAS | P1 |
| 6 | 文档滞后/新增 secret 未文档化 | D9 | README iter6；MATURITY 无 iter7/8；runbook 顶层 workflow_id 写错；deploy README 缺 `distributor-service-token` | 回写 README/MATURITY/runbook/deploy README，补 iter7/8 ADR | P1 |
| 7 | 价值口径未改 | D2/D10 | `metrics_service.py` 仍对所有 SUCCEEDED 计人时；adoption_rate 分母 adopted+rejected | 人时只计 adopted/edited；另列候选 | P1 |
| 8 | compose 开发栈 bundle 被挂载覆盖 | D1/D8 | `docker-compose.yml` `../../platform:/app` 遮蔽 `/app/workflows`，无 TIDAL_WORKFLOW_DIR | 改挂载 `/app/platform` 或单独挂 workflows；启动 fail-closed | P2 |
| 9 | 56 条职能故事无 WorkflowDef；22 条裸目标需补详情 | D2 | iter7 统计仍成立；example_params 不完整 | 分批补定义/模板 | P2 |
| 10 | 真实 10k、CNPG operator、KVM、云端 CI、promtool | D3/D7/D4/D8 | 未执行 | 按 P2 清单生产执行 | P2 |
| 11 | 无云端 Git provider HTTP 契约、计价静态 | D10 | 现有接口基于本地 git host | 接 GitHub/GitLab API 与计价 | P2 |

---

## 5. 反 inflate：本轮仍不得宣称

1. "生产镜像已包含工作流包"——控制面镜像成立；**沙箱镜像 `agent-runtime` 因构建断言写错而不可构建**，不能笼统宣称"镜像已就绪"。
2. "生产集群已验证价值闭环"——仅本机进程内真实组件 + Helm 静态渲染；未在真实 K8s 部署本提交。
3. "周期订阅按 cron 自动运行"——Helm 默认 ticker 关闭且无 CronJob，只有手动触发。
4. "14 条周期故事满足验收"——工作流可执行，但产物/DAG 未实现故事级结构化验收（死链计数、环比、xlsx 等）。
5. "四眼审批并发安全"——PG 整行 upsert 存在签名丢失窗口；同 args_hash 重派会保留已签，但并发签署未做 CAS。
6. "沙箱步骤审计可追溯"——引擎未注入 audit，仍 no-op。
7. "docker compose 可提交工作流"——bind mount 遮蔽 `/app/workflows`，catalog 为空。
8. "价值人时统计真实"——所有 SUCCEEDED 计系数人时，未采纳也计入；采纳率分母非"已交付"。
9. "真实 10k / CNPG operator / KVM / 云端 CI / 覆盖率"——仍未执行。

可以宣称的是：5 项指定 P0 在生产装配与 HTTP 行为层面**真实闭合**；3500/46/0 默认套件、真实 PG integration 67/1/0、agent-runtime 942/1、deploy 229/8、console 42/243 全绿；价值主链在进程内真实 app/引擎/handler 下端到端可执行。**P0-1 的沙箱镜像构建阻塞必须修复并实跑构建后才能宣称"生产可执行"。**

---

## 6. 停止条件判定

**整体 94.70 < 95，未达到 `MATURITY.md` 的停止条件。** 关键剩余缺口只有一个 P0 级构建阻塞，但它足以让"生产可执行"不成立：

- `agent-runtime/Dockerfile:49` 的 `glob('*.yaml')` 应改为 `rglob('*.yaml')`（或按根层 15 个定义改成 `>=14`，但语义上应统计递归 150）。
- 修复后必须实跑 `docker build -f agent-runtime/Dockerfile .`（或 CI `build-agent-runtime` 作业），并让 `deploy/tests` 对该断言做行为级校验（例如真正构建或在测试里复现 wheel 布局），而不是只断言字符串存在。
- 预计上述修复后 D1/D8 各回升 1–2 分，整体进入 **95.0–95.3**；在此之前不应宣布停止。
- 建议同时补 P1 #2（订阅自动调度）、#4（沙箱审计）、#5（审批并发）、#6（文档回写），以形成更安全的边际。

**结论：本轮 6 项 P0 为 5 项闭合 + 1 项部分闭合（P0-1），价值循环进程内可用、生产沙箱镜像不可构建，整体 94.70，未达 ≥95。** 下一轮应优先修复一行断言并实跑镜像构建，再做一次快速复评。

---

## 附录：关键证据索引

| 主题 | 文件 / 测试 |
|---|---|
| 镜像构建阻塞（本轮关键） | `agent-runtime/Dockerfile:44-49`、`.github/workflows/ci.yml:179-196`、`deploy/tests/test_helm_chart.py:501-527`、`services/runner/renders/job.py:255-256` |
| 镜像与 Helm | `deploy/docker/Dockerfile`、`agent-runtime/pyproject.toml`、`deploy/helm/tidal-agent/templates/{configmap-platform,deployment-distributor,service-platform,networkpolicy-platform,serviceaccount-rbac}.yaml` |
| 订阅 | `platform/services/apiserver/services/subscription_service.py`（`_require_known_workflow`）、`routers/subscription.py`、`agent-runtime/workflows/US-2*.yaml`、`console/src/pages/SubscriptionsPage.tsx`、`console/tests/iter7P0.test.tsx` |
| 模板/参数 | `platform/services/apiserver/services/template_service.py`、`handler_contract.py`、`services/apiserver/services/task_submit.py:501`、`agent-runtime/tidal_runtime/main.py:99-116` |
| 审核内容/详情 | `platform/services/runner/review_artifacts.py`、`platform/services/wiring/production.py:469-484`、`services/apiserver/services/task_inspection.py`、`test_iter7_p0_runner.py`、`test_iter7_p0.py` |
| 审批 | `platform/tidal/task_approval.py`、`tidal/adapters/pg_task_approval.py`、`alembic/versions/0016_task_approvals.py`、`services/apiserver/routers/approvals.py`、`services/task_approval_service.py`、`agent-runtime/tidal_runtime/step_handlers/{approval_gate,approval_client}.py`、`console/src/components/tasks/TaskApprovals.tsx` |
| 分发 | `platform/services/apiserver/distributor_client.py`、`platform/services/distributor/{main,routes,app}.py`、`services/apiserver/services/review_service.py`（`_param_sources`） |
| 测试 | `platform/tests/unit/apiserver/test_iter7_p0.py`、`platform/tests/unit/runner/test_iter7_p0_runner.py`、`platform/tests/integration/test_workflow_submit_e2e.py`、`test_workflow_production_e2e.py`、`test_pg_task_approval.py`、`agent-runtime/tests/test_approval_http_store.py`、`deploy/tests/test_helm_chart.py` |
| 文档缺口 | `README.md:6-29`、`plans/MATURITY.md`（无 iter7/8 行）、`plans/specs/07-runbook.md:549-589`、`deploy/README.md:56-58` |