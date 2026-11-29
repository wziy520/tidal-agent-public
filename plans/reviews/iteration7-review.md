# TidalAgent 迭代 7 独立复评（价值断链修复后）

> 评审角色：独立成熟度评审专家（fresh eyes，非实现方；不沿用迭代 6 自评口径）
> 评审日期：2026-11-24 ｜ 代码基线：`6801030 feat: fix-D UI polish + close all value-fix residuals`（工作树干净）
> 评分基准：`plans/MATURITY.md`（10 维/权重 100，停止条件 ≥95，反 inflate 规则）
> 对比基准：iter6 95.06、iter5 95.1、iter4 93.6
> 审查输入：`chain-value-rnd.md`（26 项）、`chain-value-business.md`（27 项）、`ui-design-audit.md`（38 项）、`master-fix-plan-v2.md`（91 项）、`p2-completion.md`
> **本轮结论：整体 94.5 / 100，未达到 ≥95 停止条件。** 价值主链已从"端到端可执行 0"提升为"进程内真实引擎可执行"，但生产部署装配、分发服务部署、周期订阅可用性、遗留参数保真、审核内容生产、审批闭环、价值口径仍有七类实证缺口（详见 §5/§6）。这些缺口不是文档瑕疵，而是可在本机复现的行为缺陷。

---

## 0. 评审方法与取证边界（反 inflate）

本轮不接受提交信息、文档自述或"测试文件存在"作为能力证据。每个给分落到三类之一：**本轮亲自执行的命令输出、可定位的代码路径、可复现的行为脚本**。对"代码存在但生产装配未接线"的能力，明确降级并标注；对"真实 10k/CNPG operator 未实跑"的维度，沿用用户裁定的上限。

### 0.1 本轮亲自复跑的命令与结果

| 项 | 命令 | 结果 |
|---|---|---|
| 平台默认全量 | `cd platform && .venv/bin/python -m pytest tests -p no:warnings -r fE` | **3483 passed, 45 skipped, 0 failed**（102.91s） |
| 平台真实 PG/Redis | `TIDAL_TEST_PG_DSN=postgresql+asyncpg://postgres:tidal@localhost:55432/tidal_iter7 TIDAL_TEST_REDIS_URL=redis://localhost:56379/1 pytest tests -o addopts=""` | **3523 passed, 5 skipped, 0 failed**（116.03s） |
| agent-runtime 全量 | `cd agent-runtime && PYTHONPATH=../platform:. pytest tests` | **938 passed, 1 skipped**（17.57s） |
| 工作流契约 | `pytest agent-runtime/tests/test_workflow_contract_fixes.py` | **40 passed**（135 定义加载、真实引擎 US-301/US-401 等） |
| 提交→执行 e2e | `pytest tests/integration/test_workflow_submit_e2e.py tests/integration/test_workflow_production_e2e.py` | **13 passed** |
| 工作流/审核/订阅单测 | `pytest test_workflow_submit.py test_workflow_catalog.py review/ test_subscription*.py test_clearance.py` | **170 passed** |
| 部署测试 | `HELM_BIN=/tmp/helm-dl/darwin-amd64/helm pytest deploy/tests` | **227 passed, 8 skipped** |
| 控制台测试 | `cd console && npm test` | **41 files / 240 tests passed**（451.64s） |
| 控制台构建 | `cd console && npm run build` | **exit 0**，`✓ built in 20.77s` |
| ruff | `platform/.venv/bin/ruff check .`（platform / agent-runtime / scripts+deploy tests） | **All checks passed**（ruff 0.17.6） |
| Helm 渲染/lint | `helm template` + `helm lint` | 89 docs；**lint 0 failed** |
| Kustomize/Compose | `kubectl kustomize base/cnpg/admissionwebhook`、`docker compose config` | 全部通过 |
| Alembic | `alembic heads` | 单一 head `0015_subscriptions` |

### 0.2 与用户口径的差异说明

- 用户口径 3484/0；本轮默认套件 3483 passed + 45 skipped，差异 1 例为环境相关 skip（与 iter6 的 3130/39 同类），**0 failed 成立**。
- 真实 PG 集成 3523/5/0，iter6 的 2 个确定性红测（policy 回落、changeset 固定时钟 CAS）已消失，**工程质量缺口真实闭合**。
- 未重测覆盖率；未在 GitHub 云端跑 CI；promtool 本地缺失（deploy 8 例跳过）。

---

## 1. 十维评分表

| 维度 | 权重 | 本轮得分 | 加权 | iter6 | Δ | 一句话结论 |
|---|---:|---:|---:|---:|---:|---|
| D1 架构与设计 | 12 | 95% | 11.40 | 96 | -1 | 契约/密级/目录模块清晰；但遗留参数适配丢字段、生产装配缺工作流包 |
| D2 核心功能 | 14 | 94% | 13.16 | 96 | -2 | 135 工作流进程内真实可执行；周期故事、模板分发、评审内容、生产入口仍断 |
| D3 规模与性能 | 10 | 90% | 9.00 | 90 | 0 | 真实 10k 仍未跑，按用户上限 90 |
| D4 安全与隔离 | 16 | 95% | 15.20 | 96 | -1 | 密级下限/评审人分离/L3 禁自动同步/L4 禁导出真闭合；审批门仍不可签 |
| D5 企业集成 | 12 | 95% | 11.40 | 95 | 0 | PLM/MES/QMS 真实只读适配器；其余 41 连接器仍目录级 |
| D6 数据主权 | 8 | 96% | 7.68 | 96 | 0 | 默认 RPZ/egress/自检/气隙未变 |
| D7 可观测与运维 | 10 | 96% | 9.60 | 96 | 0 | 默认 CNPG/LGTM/AM 未变；无新增运维缺口 |
| D8 工程质量 | 10 | 96% | 9.60 | 95 | +1 | 默认/PG/控制台/agent-runtime/deploy 全绿，真实 PG 0 红 |
| D9 文档与 Spec | 4 | 93% | 3.72 | 93 | 0 | README/MATURITY 仍停在 iter6；runbook 工作流示例与 API 不符 |
| D10 分发与结算 | 4 | 94% | 3.76 | 96 | -2 | MR/回执/改后采纳代码完整；但生产无 distributor 部署/注入，采纳不真正投递 |
| **合计** | **100** |  | **94.52** | **95.06** | **-0.54** | **未达 ≥95 停止条件** |

加权核对：11.40+13.16+9.00+15.20+11.40+7.68+9.60+9.60+3.72+3.76 = **94.52 ≈ 94.5**。

**评分取向**：本轮修复是真实且高价值的——"提交→执行"从 0 到 1，密级/评审人/回执/UI 均有可执行证据，工程质量显著改善。但"生产可执行"仍差部署装配的最后一步，且审核内容与周期订阅存在可复现的行为断裂。因此整体较 iter6 **下降 0.54**：不是修复无效，而是 iter6 的 D2/D10 分被价值审计证明偏高，本轮按真实行为回调。

---

## 2. 价值闭环实证（本轮亲自跑，非引用测试名）

### 2.1 进程内全链脚本（真实 app + 真实 WorkflowHost + 真实 DAG 引擎）

编排方式：`create_app(memory_bundle)` + `build_workflow_host(agent-runtime/workflows)` + `build_production_runtime(workflow_catalog, workflow_handlers, workflow_context_factory)`，仅 MCP/LLM/对象存储使用内存边界。实测输出：

| 阶段 | 实际结果 | 判定 |
|---|---|---|
| 提交 | `POST /api/v1/tasks`（`workflow_id=US-301`, L3, `reviewer_uid=reviewer-1`）→ **201**，params 被 `params_schema` 校验并注入 `workflow_id` | ✅ 真实 |
| 执行 | ADMITTED→reconciler→真实 `WorkflowEngine` 跑完 DAG，状态 RUNNING，产物对象 **8 个**（含 manifest） | ✅ 真实引擎/handler |
| 审核队列 | `GET /review/queue` 以 reviewer 身份返回该卡片，`risk_level=high` | ✅ 评审人可见 |
| 越权拦截 | owner 采纳 L3 → **403 `high-clearance review requires the independent reviewer`** | ✅ 评审人分离生效 |
| 采纳 | reviewer 采纳 → **200**，`review_state=adopted` | ✅ |
| 反馈 | `POST /tasks/{id}/feedback`（2.5h/质量5/有用4）→ **201** | ✅ |
| 度量 | `GET /metrics/adoption` → `adopted=1, decided=1, adoption_rate=1.0`；`GET /metrics/value` → `hours_saved=2.5` | ✅ 可读 |
| 详情 | 同一 reviewer `GET /review/{id}` → **404 `task not found`**（owner 200） | ❌ 见 §2.2 |

结论：**主链在"进程内真实组件"层面已经贯通**，这是相对 iter6 的实质进步；但 reviewer 详情 404 与生产分发缺失使"部署后真实贯通"仍不成立。

### 2.2 本轮独立发现的确定性行为缺陷（均可复现）

**F1 评审人打不开详情抽屉（L3/L4 核心循环）**
- 现象：reviewer 在队列能看到卡片、能采纳，但 `GET /review/{task_id}` 返回 404 `task not found`。
- 根因：`ReviewService.detail()` 调用 `TaskInspectionService.artifacts()/events()`，后者走 `TaskService._authorized_task`，其 employee 分支仅允许 `owner_uid == principal.uid`（`platform/services/apiserver/services/task_service.py:258-261`）。评审人 ACL 只加在 review queue/adopt，未加到 inspection。
- 影响：L3/L4 的"独立评审人"是唯一决策者，却看不到任务事实/产物/日志，核心循环中的"决策上下文"对该角色断裂。现有测试只覆盖 owner 详情与 reviewer 队列/采纳，未覆盖 reviewer 详情。

**F2 周期订阅预置故事全部不可触发**
- 现象：创建 `US-210` 订阅成功（201），`POST /subscriptions/{id}/trigger` → **404 `unknown workflow: US-210`**。
- 根因：`PERIODIC_STORY_PRESETS` 的 14 个 `story_id`（US-210/213/214/217/231/235/238/242/244/246/247/249/252/254）指向不存在的 WorkflowDef——`agent-runtime/workflows` 只有 69 个 US-3xx + 66 个 US-4xx；订阅创建时 `_validate_workflow_id` 只做正则，不查目录（`subscription_service.py:656-661`）。
- 影响：fix-C 宣称的"14 条周期故事"实际 **0 条可运行**；控制台也没有订阅创建入口（`console/src` 无 subscription 页面/路由），用户无路可达。

**F3 模板路径配置分发仍 400（P0-3 未闭合）**
- 现象：`prd-structure` / `ticket-classify` 模板提交带 `distribution:[{kind:"file_sync"}]` → **400 `Additional properties are not allowed ('distribution' was unexpected)`**。
- 根因：种子模板 schema `additionalProperties:false` 只声明业务字段（`seed_templates.py:8-56`），`TemplateService.apply_for_submit` 在剥离 envelope 之前先对 `merged_params` 做 schema 校验（`template_service.py:77-78`）。向导仍会注入 `distribution/context_refs/mcp_tools`（`TaskWizard.tsx:267-279`）。
- 影响：非技术用户"选模板 → 配置交付目标"仍不可用；只有 review 模板补了 `adoption_distribution`，doc/data/code 模板未补。

**F4 遗留参数适配丢失业务字段，代码类"采纳→MR 默认"失效**
- 现象：`code_dev` 提交 `repo_url=https://git.example.com/org/demo` 后，持久化 params 变为 `{mode, repo:{url,ref}, targets, rules}`；审核队列 `distribution: []`，采纳回执为空。
- 根因：`adapt_task_params` 用 runtime handler 形状替换业务 params（`handler_contract.py:171-181`），而 `_repo_coordinates` 只识别 `repo_url/git_host/repo_path`（`review_service.py:808-825`），适配后为 `None`，默认 MR 目标不再生成；同理 `instruction` 被丢弃，diff 兜底退化为 `result at s3://...`。
- 影响：**工作流路径**（含显式 `distribution` 详情）采纳可建 MR；**legacy code_dev/code_eval 路径**默认 MR 断。测试用 `RecordingDistributor` 直接返回记录，绕过了 planner，因此未暴露。

**F5 审核内容生产者仍不存在**
- 全仓对 `task:artifacts:` 只有读取（`review_service.py:771-777`、`task_inspection.py:204`），无生产写入；runner 终态只写 `result_uri`（`reconciler.py:336-338`），artifact manifest 的 `files` 未回写审核缓存。
- 结果：卡片 `diff_summary` 恒为 `result at <uri>`、`ai_self_review` 恒为通用句、`document_preview` 为空；详情抽屉的产物列表在生产退化为单个 `manifest.json`。fix-B 的 diff/预览 UI 只有"壳"，没有真实数据源。

**F6 生产装配：控制面镜像没有工作流包，Helm 也没有分发服务**
- `deploy/docker/Dockerfile:19-24` 只 COPY `pyproject/tidal/services/alembic`，未 COPY `agent-runtime/workflows`；Helm 未设置 `TIDAL_WORKFLOW_DIR` 也未挂载 `/app/workflows`（`grep workflows deploy/` 仅命中 compose Dockerfile 与一句注释）。
- `default_workflow_root()` 的候选在镜像内为 `/agent-runtime/workflows`、`/app/agent-runtime/workflows`、`/app/workflows`、`/etc/tidal/workflows`，均不存在 → 目录为空 → `POST /tasks` 的 `workflow_id` 一律 404。**该缺陷在 Helm 与 compose（`../../platform:/app` 覆盖镜像内 `/app/workflows`）同时成立**，只在"从仓库源码直接运行"时可用。
- Helm `templates/` 无 distributor/notifier 服务；`services/apiserver/main.py` 构造 `create_app` 时未注入 distributor。采纳只写 `review.adopted` outbox，全仓无消费者（`grep review.adopted` 仅测试与 producer）。生产采纳不会真正建 MR/同步文件，回执为空。

**F7 审批门身份未解析、无任务审批 API**
- `approval_gate.py:187-195` 仍 `str(uid)`，而 16 个 大型科技制造企业 定义的 `approvers: - role:domain-owner` 会变成伪 uid；控制面只有凭据审批（`routers/credentials.py`），无 `/tasks/{id}/approvals`；生产默认 `InMemoryApprovalStore`。
- 影响：US-337/353/359/330/331 等 L3/L4 审批步无人可签，任务反复挂起；与"D4 审批链"评分直接相关。

---

## 3. 分维详评

### D1 架构与设计：95（iter6 96，-1）

**给分**
- 单一契约：`WorkflowDef.params_schema` 驱动 `validate_submission`，信封键（`distribution/clearance/context_refs/mcp_tools`）与业务参数分离，L4 导出在提交期拒绝（`template_support.py:445-511`）。
- 密级策略抽成纯函数模块 `tidal/clearance.py`（下限、评审人选择、采纳分发分级），可测试、可复用。
- 生产入口真正接线：`services/runner/main.py:117-126` 加载 catalog/handlers 注入组合根；`agent-runtime/tidal_runtime/main.py:366-380` 对"命名工作流但目录缺失" **fail-closed**，不再静默降级 legacy。
- 批量/矩阵：`BatchSpec` 全量校验、all-or-nothing、幂等重放返回全部子任务。

**扣分**
- `handler_contract` 用 runtime 形状**覆盖**业务 params 而非并存，导致 review/distribution 的原始语义丢失（F4），是契约分层的设计债。
- 生产装配缺工作流包/分发服务（F6），"架构正确"未落到部署。
- 沙箱侧 `WorkflowHost.run` 构造引擎时未注入 audit sink（`workflow_host.py:184-190`），步骤级审计仍 no-op（iter6 P1-1 未闭合）。

### D2 核心功能：94（iter6 96，-2）

**给分（本轮真实增量）**
1. **135 工作流可提交**：`GET /workflows` 目录 136 条（135 US + code-review 楔子）；`POST /tasks` 接受 `workflow_id` 并做 schema/密级校验；对 136 条逐个以 example params 校验，**114 条直接通过**，其余 22 条为 `git_push/file_sync` 裸目标，需用户提供 host/repo（设计使然，补详情后 US-407/US-416 实测通过）。
2. **真实可执行**：13 个 e2e 用真实 catalog+handlers+engine 跑 US-301/333/401/405，步骤全部完成并产出 artifact；本轮脚本再跑 US-301 产出 8 个对象。
3. **legacy 五类契约修复**：`adapt_handler_params` 把 doc/data/review/code_dev/code_eval 转成 runtime 模型，`prd-structure` 模板 → 真实 DocHandler 产出 manifest（e2e 绿）；`classify/extract` 算子已实现（`data/ops.py`、`data/handler.py`）。
4. **密级与评审人**：L3/L4 下限不可降、L3 禁自动 file_sync、L4 禁导出、评审人非 owner、采纳越权 403（实测）。
5. **批量/矩阵**：US-101/103/106/425 的父子/批次语义有模型与端点（`batch_id/index/size`，alembic 0014）。

**扣分（决定性）**
- 周期订阅 14 条预置故事 0 可运行（F2），且无控制台入口——"配置一次自动跑"的价值未兑现。
- 56 条职能故事仍无 WorkflowDef，只有 6 个模板；`classify/extract` 有算子但除 `ticket-classify` 外无故事级定义/验收。
- 模板路径分发 400（F3）；legacy 代码默认 MR 断（F4）；审核卡片无真实 diff/预览（F5）。
- 生产 apiserver 无工作流包（F6），"部署后提交 135 工作流"不成立。
- reviewer 详情 404（F1），L3/L4 核心循环的角色体验断裂。

### D3 规模与性能：90（0）

沿用 iter4 真实 3 节点 kind + Kueue 1000/600 Job 证据（本轮未复跑）；真实 10k 未实跑，按用户裁定上限 90。P2 的 10k 生产脚本/护栏/清单已就绪（`scripts/production_10k_loadtest.sh`、22 项测试），但仍不是实测证据，不据此上调。

### D4 安全与隔离：95（iter6 96，-1）

**给分**
- 密级下限：提交/模板/治理三路 `resolve_clearance` + `enforce_clearance_floor`；Task 模型强制 `data_level ≥ clearance`、L3/L4 `reviewer_uid != owner_uid`（`models.py:170-186`）。
- 评审人分离：`can_view_review/can_decide_review`；L3 owner 采纳实测 403，reviewer 200。
- 采纳分发：L3 不自动 file_sync，L4 遇 export kind 直接拒绝（`clearance.py:299-341`）。
- workflow-aware gVisor 分级仍生效；gVisor 逃逸 9/0、KMS/WORM/egress 默认拓扑证据沿用 iter4/5。

**扣分**
- 审批门不可运营（F7）：角色不解析、无审批 API、默认内存 store；16 个含审批步的工作流在真实部署中无法完成 L3/L4 签批。这是安全链而非体验项。
- 沙箱步骤审计未注入（P1-1），L3/L4"读了哪些文件/调了哪个端点/token 数"仍不可查。
- KVM/NetworkPolicy 横向/HSM 未验（沿用旧缺口，不重复扣）。

### D5 企业集成：95（0）

**给分**：PLM/MES/QMS 三个真实只读适配器（各 4 工具，凭据服务端注入、`tool_uid` 固定、审计 fail-closed），`connectors/catalog.py` 注册，85 项定向测试；OAuth2 SSO、SCIM Users、org_unit、Harbor imagePullSecrets 仍在。
**扣分**：41 个连接器仍目录元数据；PLM/MES/QMS 未在真实上游联调；Helm 未预置三者的 base_url（需租户配置），实际启用需运维操作；SCIM Groups/跨副本幂等/Harbor 扫描仍未闭环。

### D6 数据主权：96（0）

默认 RPZ、egress 网关（启动自检/deny DoH·DoT/审计）、模型网关主权自检、气隙 A/B/C 未变；无新增反证。仍未做零外连抓包与气隙导入实操（沿用旧口径）。

### D7 可观测与运维：96（0）

默认 CNPG 3 副本/Pooler/备份、LGTM/Alertmanager、pgBouncer RTO 2.215s/RPO 0 证据沿用；本轮 deploy 227/8 通过。CNPG operator 级 failover/PITR 仍未演练（P2 脚本/清单就绪）；Alertmanager/Grafana 仍不在 Helm；promtool 本地缺失。

### D8 工程质量：96（iter6 95，+1）

**给分**
- 默认 3483/45/0；真实 PG/Redis **3523/5/0**（iter6 的 2 红已修）；agent-runtime 938/1；console 41 文件/240 用例；deploy 227/8；ruff 三处全绿；单一 alembic head。
- 新增价值链回归：工作流提交/目录/密级/评审人/回执/订阅/连接器/UI 对比度/diff/history 均有用例。
- TDD 痕迹明显：`test_review_distribution.py`、`test_review_clearance.py`、`test_workflow_submit.py`、`test_subscription*.py` 等先写约束。

**扣分**
- F1–F5 都是"测试未覆盖的行为"，说明测试设计仍偏向 happy path：reviewer 详情、订阅真实触发、模板+分发、legacy 参数保真、artifact 内容生产均无端到端断言。
- 未重测覆盖率；CI 未在 GitHub 云端跑；promtool 缺失。

### D9 文档与 Spec：93（0）

**给分**：runbook 增补工作流镜像/目录/提交验证（§11.3 附近）；spec 13/13a/13b/15 仍在。
**扣分**：`README.md` 仍写"迭代 6 / 3138 通过 / 控制台 181 / 94%"，未回写 3483/240/iter7；`MATURITY.md §三` 无 iter7 行；无 iter7 ADR；runbook 提交示例写"params 必须带 workflow_id"，而实际 API 要求顶层 `workflow_id`（按示例提交会走 legacy 并被类型模型拒绝或降级），会误导运维。

### D10 结果分发与结算：94（iter6 96，-2）

**给分**
- `_normalised_adoption_task`：代码目标强制 `create_mr=True`；工作流裸 kind 用 `repo_url` 坐标补全；无 git 目标的代码任务补默认 MR；L3/L4 分级拦截。
- 回执：`DistributionRecord` → `{state,mr_url,commit,uri,error}` 写回 task.params 并在历史/详情持续可见；失败也落 `failed` 回执（`test_adoption_failure_is_recorded_as_receipt`）。
- 改后采纳：`edited_artifact` 落 params，`result_override_bytes()` 被 git/file/changeset 四个执行器消费（`gitproxy.py:211`、`filesync.py:172`、`changeset.py:725`）。
- 凭据 branch scope、MR 重试不重推、SSRF 修正、BU showback 仍成立。

**扣分**
- 生产无 distributor 服务/注入（F6），采纳回执为空、MR 不产生；outbox 无消费者。
- legacy code_dev 默认 MR 因参数适配失效（F4）。
- 无云端 Git provider HTTP 契约；计价仍静态。

---

## 4. 与 iter6 对比

| 维度 | iter6 | 本轮 | 变化与依据 |
|---|---:|---:|---|
| D1 | 96 | **95** | 真实接线与契约改善；但参数覆盖式适配、生产装配缺口、沙箱审计缺失 |
| D2 | 96 | **94** | 0→1 的提交执行突破；但周期/模板分发/审核内容/生产入口/reviewer 详情断裂 |
| D3 | 90 | **90** | 无新增实测 |
| D4 | 96 | **95** | 密级/评审人真闭合；审批门不可签、步骤审计缺失 |
| D5 | 95 | **95** | +PLM/MES/QMS；仍无真实联调/其余连接器 |
| D6 | 96 | **96** | 无变化 |
| D7 | 96 | **96** | 无变化 |
| D8 | 95 | **96** | 真实 PG 2 红消除，四套件全绿 |
| D9 | 93 | **93** | 文档未回写，runbook 示例与 API 不一致 |
| D10 | 96 | **94** | 代码与回执完整；生产分发未部署、legacy MR 断 |
| **整体** | **95.06** | **94.5** | **iter6 的 D2/D10 偏高被价值行为校正** |

**必须说明**：这不是"修复导致退步"，而是"上一轮把 D2/D10 记在测试级证据上"。本轮把同一批能力用真实行为重测后，发现生产装配和内容生产仍未完成，因此按反 inflate 规则回调。

---

## 5. 剩余缺口排序（按对 95 的影响）

| # | 缺口 | 影响维度 | 证据 | 修复建议 | 优先级 |
|---:|---|---|---|---|---|
| 1 | 控制面镜像/Helm 无工作流包 | D1/D2/D10 | `deploy/docker/Dockerfile:19-24`；`grep workflows deploy/helm` 无命中；compose bind mount 覆盖 `/app/workflows` | 镜像 `COPY agent-runtime/workflows /app/workflows`；Helm 设 `TIDAL_WORKFLOW_DIR=/app/workflows`；启动时目录为空即 fail-closed | **P0** |
| 2 | 生产无 distributor 部署/注入，采纳不投递 | D10/D2 | `services/apiserver/main.py:44-57` 未传 distributor；Helm 无 distributor 模板；`review.adopted` 无消费者 | 部署 distributor 服务并让 apiserver 通过内部 HTTP 调用，或消费 outbox；把回执写回做成生产默认 | **P0** |
| 3 | 14 条周期订阅预置不可运行 + 无 UI | D2 | `subscription_service.py:102-203` 指向不存在的 US-2xx；实测 trigger 404；console 无 subscription | 补 US-2xx WorkflowDef（或把预置改绑可执行工作流）；创建订阅时查目录并拒绝未知 id；控制台加订阅页 | **P0** |
| 4 | 模板 + 分发 400；legacy 参数丢失 | D2/D10 | 实测 400；`handler_contract.py:171-181` 覆盖 params；`review_service.py:808-825` 找不到坐标 | 模板 schema 接受/剥离 envelope；保留 `original_params` 供 review/distribution，或适配器同时写 `repo_url/instruction` 快照 | **P0** |
| 5 | 审核内容无生产者；reviewer 详情 404 | D2/D4 | `task:artifacts` 仅读；`task_service.py:258-261` owner-only 被 inspection 复用 | 终态写 cache（manifest/预览/diff/self_review）；inspection 授权纳入 reviewer（`can_view_review`） | **P0** |
| 6 | 审批门角色不解析、无任务审批 API | D4 | `approval_gate.py:187-195`；无 `/tasks/*/approvals` | 角色→uid 解析 + 控制面审批端点 + 持久化 store（PG/共享卷） | P1 |
| 7 | 沙箱步骤审计未注入 | D4 | `workflow_host.py:184-190` 无 audit | 注入审计 sink 或回传步骤审计到 `/events` | P1 |
| 8 | 价值口径：所有 SUCCEEDED 计人时；采纳率分母非 Q3 | D10/D2 | `metrics_service.py:153-170`；`_rate(adopted,rejected)` | 人时只计 adopted/adopted_edited，另列候选；采纳率用"已交付"分母 | P1 |
| 9 | 文档未回写、runbook 提交示例错误 | D9 | README:6-20；MATURITY 无 iter7；runbook §11.3 | 回写 3483/3523/240；修正 workflow_id 顶层示例；补 iter7 ADR | P1 |
| 10 | 队列无分页/概览/批量风险清单；高风险管理弱 | D2 体验 | `ReviewWorkbench` 固定 limit 50；批量弹窗仅通用文案 | 分页/搜索/计数概览；批量按风险分组并要求确认 | P2 |
| 11 | 真实 10k / CNPG operator / KVM / 云端 CI | D3/D7/D4/D6 | 沿用旧证据 | 按 P2 清单生产执行 | P2 |

> 修复 #1–#5 后，D1/D2/D10 各可回升 1–3 分，整体进入 **96+**；只做 #1+#2 也能到 **95.2 左右**。因此当前 94.5 属于"接近但未达"，不是"远未达"。

---

## 6. 反 inflate：本轮仍不得宣称

1. "生产环境可提交 135 工作流"——镜像/Helm 缺工作流包，实测/代码路径均不成立（仅源码运行与 compose 镜像构建可用，compose bind mount 又覆盖）。
2. "采纳即建 MR（生产）"——生产无 distributor 部署/注入；仅在测试注入 fake 或 memory stack 下成立。
3. "14 条周期故事已可用"——预置指向不存在的定义，实测 404；且无控制台入口。
4. "模板路径可配置分发/MCP"——doc/data/code 模板 schema 仍拒绝 envelope，实测 400。
5. "审核卡片有真实 diff/预览/AI 自评"——无 `task:artifacts` 生产者，生产恒为 URI/通用句。
6. "L3/L4 评审闭环完整"——评审人能采纳但打不开详情；审批门无人可签。
7. "价值人时统计真实"——所有 SUCCEEDED 计系数人时，未采纳也计入。
8. "真实 10k / CNPG operator / KVM / 云端 CI"——仍未执行。
9. "135 定义全部无参数即可提交"——22 条裸分发目标需用户补 host/repo，example_params 不完整。
10. "工作流步骤审计可追溯"——沙箱引擎未注入 audit，no-op。

---

## 7. 结论与停止条件判定

本轮是**价值断链修复的真实落地**：提交→执行的参数契约从"三套互不兼容"收拢为 `params_schema` 单一真源；135 个 大型科技制造企业 工作流第一次可以在真实 app + 真实 catalog + 真实 DAG 引擎 + 真实 handler 下端到端跑出产物；密级下限、评审人分离、L3/L4 分发限制、采纳回执、改后采纳、UI 详情/历史/批量反馈/对比度均有可执行证据；真实 PG 2 红清零，四套件全绿。这些都不是文档自述。

但本轮同样用实证发现了五类会阻断"生产价值闭环"的缺口：**部署装配（#1/#2）、周期订阅（#3）、参数保真与模板分发（#4）、审核内容与 reviewer 详情（#5）**，另有审批、审计、价值口径三类治理缺口。它们中的每一类都能在本机复现，且直接落在核心循环上。

**停止条件判定：整体 94.52 < 95，未达成。** 与 iter6 的 95.06 相比下降 0.54，原因是把 D2/D10 从"测试级可执行"校正为"真实行为可执行"。若用户接受"进程内真实引擎 e2e"作为验收口径、并认为生产装配属于下一阶段，则本轮可视为 **94.5 的高水位**；但按 `MATURITY.md` 的"可验证能力 + 生产可执行"原意，**不应宣布停止**。

**建议的最小闭合路径（预计 1–2 天）**：先做 #1（镜像/Helm 工作流包）+ #2（distributor 部署/调用）+ #5（artifact cache 生产者 + reviewer 详情授权），这三项直接决定"提交→执行→审核→采纳→分发"能否在部署环境真实成立；再做 #3（订阅真实工作流/UI）与 #4（参数保真/模板 envelope），整体可稳定到 96+，届时再启动 iter8 复评。

---

## 附录 A：本轮实测输出摘要

```
default suite:            3483 passed, 45 skipped, 0 failed (102.91s)
real PG/Redis suite:      3523 passed, 5 skipped, 0 failed (116.03s)
agent-runtime:            938 passed, 1 skipped (17.57s)
workflow contract:        40 passed
workflow submit e2e:      13 passed (US-301/333/401/405, real engine+handlers)
workflow/review/sub:      170 passed
deploy:                   227 passed, 8 skipped (promtool/live env)
console:                  41 files / 240 tests passed (451.64s); build exit 0 (20.77s)
ruff 0.17.6:              All checks passed (platform / agent-runtime / scripts+deploy)
helm template:            89 docs; helm lint 0 failed
kustomize/compose:        OK; alembic single head 0015_subscriptions
catalog:                  136 workflows (135 US + code-review); 114/136 valid with example_params;
                          22 need git_push/file_sync details; US-407/US-416 valid after details
value loop (script):      submit 201 -> engine RUNNING (8 artifacts) -> reviewer queue item
                          -> owner adopt 403 -> reviewer adopt 200 -> feedback 201
                          -> adoption_rate 1.0 -> hours_saved 2.5
reproduced defects:       US-210 trigger 404; template+distribution 400;
                          legacy code planned distribution []; reviewer detail 404
```

## 附录 B：关键证据索引

| 主题 | 文件/测试 |
|---|---|
| 统一契约/适配 | `platform/services/apiserver/handler_contract.py`、`platform/services/apiserver/template_support.py:445-557`、`platform/services/apiserver/services/task_submit.py:386-443` |
| 密级/评审人 | `platform/tidal/clearance.py`、`platform/tidal/models.py:170-186`、`platform/tests/unit/apiserver/review/test_review_clearance.py` |
| 工作流入口 | `platform/services/apiserver/routers/workflows.py`、`platform/services/apiserver/schemas/tasks.py:190-230`、`console/src/api/workflows.ts`、`console/src/components/form/TaskWizard.tsx` |
| 生产执行接线 | `platform/services/runner/main.py:117-126`、`platform/services/runner/workflow_host.py`、`agent-runtime/tidal_runtime/main.py:330-400`、`agent-runtime/tidal_runtime/workflow_host.py:181-245` |
| 真实 e2e | `platform/tests/integration/test_workflow_submit_e2e.py`、`test_workflow_production_e2e.py`、`agent-runtime/tests/test_workflow_contract_fixes.py` |
| 采纳/回执/改后 | `platform/services/apiserver/services/review_service.py:521-648,885-918`、`tidal/models.py:190-207`、`platform/tests/unit/apiserver/review/test_review_distribution.py` |
| 订阅 | `platform/services/apiserver/services/subscription_service.py`、`subscription_cron.py`、`routers/subscription.py`、`platform/tests/unit/apiserver/test_subscription*.py` |
| 制造连接器 | `platform/services/mcpgateway/connectors/{plm,mes,qms}.py`、`connectors/catalog.py`、`platform/tests/unit/mcpgateway/test_manufacturing_connectors.py` |
| UI 闭环 | `console/src/components/review/{ReviewCard,ReviewDetailDrawer,DiffPreview,DistributionReceipt,FeedbackModal}.tsx`、`console/src/pages/ReviewWorkbench.tsx`、`console/src/styles/theme.ts`、`console/tests/{reviewDiff,reviewAccessibility,uiPolish}.test.*` |
| 缺口证据 | `deploy/docker/Dockerfile:19-24`；`deploy/helm/tidal-agent/templates/`（无 distributor、无 TIDAL_WORKFLOW_DIR）；`services/apiserver/main.py:44-57`；`services/apiserver/services/task_service.py:258-261`；`services/apiserver/seed_templates.py:8-56`；`platform/services/apiserver/services/metrics_service.py:153-170`；`agent-runtime/tidal_runtime/step_handlers/approval_gate.py:187-195` |
| 历史对比 | `plans/reviews/iteration6-review.md`、`chain-value-rnd.md`、`chain-value-business.md`、`ui-design-audit.md`、`master-fix-plan-v2.md` |