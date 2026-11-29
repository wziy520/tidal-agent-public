# User Story 深度审查与价值链修复（276 条，2026-11-25）

> 范围：`plans/usecases/`（personas-and-tech-roles 57 + business-roles 56 +
> mfg-type-manufacturing 69 + rnd-type-rnd 66 = 248 业务故事；INDEX 另含平台 US-001..028，
> 合计 **276**）、`chain-value-rnd.md` / `chain-value-business.md` 既往断链、
> `13-workflow-framework.md`、`14-product-decisions.md`、`15-review-workbench.md`。
> 代码实证：`agent-runtime/workflows|domain_handlers|tidal_runtime`、
> `platform/services/{apiserver,runner,distributor}`、`platform/tidal`。
> 方法：全量 ID/定义/模板/handler 覆盖统计 + 9 条代表性故事逐阶段端到端执行 +
> 契约/全量/真实 PG 回归。结论只采用本轮可复现证据。

## 1. 结论摘要

- **276 条故事已完成分类审查**：平台 28 条（能力已由 API 契约覆盖）；业务 248 条中
  **153 条有第一类执行入口**（149 个 WorkflowDef + 6 个故事级模板，去重 153），
  其余 95 条（57 条 US-1xx 技术岗 + 38 条 US-2xx 职能岗）走 5 个通用模板/legacy handler 或尚未建能力。
- **9 条代表性故事端到端可执行**（本轮实测）：US-101、US-201、US-210、US-233、
  US-301、US-333、US-401、US-405、US-407，覆盖 code_dev/code_eval/review/doc/data
  五类任务、大型科技制造企业/技术/职能四类来源、周期订阅、L3 独立审核与默认 MR。
- **本轮修复 6 类断链**：裸分发提交 400（17 个定义）、code_dev 意图丢失、classify/extract 未脱敏、
  北极星口径、契约缺 8 端点、示例 repo_url 不可解析。
- **尚未闭合**：3 条 P0 职能故事缺能力（US-205 视觉、US-229 内容合规、US-245 NL2SQL）、
  US-102 真实全量编译、5 个工作流需租户显式分发目标；已按价值排序列入 §7。

## 2. 276 条覆盖矩阵

| 类别 | 故事数 | WorkflowDef | 故事级模板 | 通用/legacy 入口 | 本轮 e2e | 覆盖判断 |
|---|---:|---:|---:|---|---|---|
| 平台 US-001..028 | 28 | —（平台能力） | — | apiserver/scheduler/runner/gateway | 契约 68 端点 | 能力覆盖 |
| 技术岗 US-101..157 | 57 | 0 | 0 | 5 个通用模板 + 5 类 legacy handler | US-101 | 结构可提交，语义分层 |
| 职能岗 US-201..256 | 56 | 14（周期） | 6（去重后 +4） | 5 个通用模板 | US-201/210/233 | 18 第一类，38 依赖通用 |
| 大型科技制造企业 制造 US-301..369 | 69 | 69 | 0 | 55 个去重领域 handler | US-301/333 | 第一类完整 |
| 大型科技制造企业 研发 US-401..466 | 66 | 66 | 0 | 93 个领域 handler | US-401/405/407 | 第一类完整 |
| **合计** | **276** | **149** | **6** | — | **9** | — |

补充事实：
- 工作流目录 150 条 = 149 个故事定义 + `code-review-mr` 楔子；启动时经 DAG/params_schema/
  handler/context_ref/密级校验全部通过。
- 14 条周期故事（US-210/213/214/217/231/235/238/242/244/246/247/249/252/254）均有
  WorkflowDef + `SubscriptionPreset`，默认 cron 与时区齐全。
- 21 个工作流含 `approval_gate`（US-315/316/323/324/325/326/329/330/331/332/337/351/353/359/360/361/422/430/452/460/465）；
  审批角色 `role:domain-owner` 等由服务端解析为不同活跃成员，fail-closed。
- 密级：L3/L4 定义均不声明 `file_sync/git_push` 导出；L3 采纳必须独立 reviewer；L4 禁止导出。
- 未建第一类的 95 条：57 条 US-1xx 可用 `code_dev/code_eval/review/doc/data` 通用模板提交，
  但故事专属验收（如 US-102 真实编译、US-111 真实模型评测、US-131 SAST triage）仍依赖
  P1 的真实执行适配器；38 条 US-2xx 中 P0 缺口为 US-205/229/245。

## 3. 价值链十阶段（C1-C10）复核

| 阶段 | 现状 | 证据 |
|---|---|---|
| C1 提交 | 顶层 `workflow_id`/`template_id`、批量子任务/矩阵、params_schema 校验、密级只上调、分发目标服务端补全 | `task_submit.py`；US-333/US-407 201；A1 修复 17 个 400 |
| C2 准入 | 租户/组织配额、PDP、soft quota、窗口与 headroom | 既有集成测试 + 真实 PG |
| C3 执行 | 150 WorkflowDef → 共享 DAG 引擎；5 类 legacy handler；大型科技制造企业 领域 handler | `_run_workflow` US-301/333/401/405/407/210 全步完成 |
| C4 检查点 | 步骤级 + CodeDev per-target / Data per-shard 子检查点；drain 75 恢复 | `workflow_engine`、handler 单测 |
| C5 产物 | manifest + 每产物 URI/sha256；US-407 实测 `review_md/path_audit/manifest.json` | `artifact_collect`；e2e artifacts 断言 |
| C6 审核 | 产物级 queue/detail、风险排序、L3 reviewer 可见/可采纳 | review 契约 10 项 + e2e US-407 |
| C7 采纳 | adopt/reject/adopt-with-edits；驳回附反馈重跑 | 契约测试；US-201/US-407 |
| C8 分发 | 代码默认 MR（从 repo/mr_ref 推导）；文件默认 `adopted/{task_id}`/`adopted/{workflow}`；L3 禁止自动 file_sync；L4 禁导出 | A1；`test_review_distribution`；US-407 git.internal/team/repo |
| C9 反馈 | 人时/质量/有用性/建议，owner-only，201/404 | US-201 feedback 201 |
| C10 度量 | 采纳率 + 新增“总交付采纳率”；节省人时新增 adopted-only 口径；showback 保留 | `test_metrics_api`；US-201 adopted_hours=2.0 |

## 4. 代表性故事端到端实测（9 条）

| 故事 | 类别 | 实测链路 | 证据 |
|---|---|---|---|
| US-101 | 技术/后端 code_dev | API 201 → legacy 适配 → CodeDevHandler succeeded；instruction 进入 prompt | `test_us101_code_dev_instruction_and_default_mr`、`test_code_dev_forwards_instruction_to_the_model` |
| US-201 | 职能/PM doc | prd-structure 模板 201 → DocHandler 产物（既有 e2e）→ adopt 200 → file_sync → feedback 201 → metrics | `test_us201_functional_doc_value_chain`、既有 `test_functional_story_template_submit_execute_and_artifact` |
| US-210 | 职能/文档周期 review | subscription create 201 → trigger 202 → workflow_id=US-210 → 引擎 5 步完成 → 死链报告 | `test_us210_periodic_subscription_runs_real_engine` |
| US-233 | 职能/客服 data | ticket-classify 201 → `pii_mask+classify` → xlsx + classify-report，masked_values>=1 | `test_us233_ticket_classify_produces_masked_xlsx` |
| US-301 | 大型科技制造企业 嵌入式 code_eval | 工作流提交 → 引擎 → 产物 | 既有 `test_mfg_rnd_story_submit_execute_and_artifact` |
| US-333 | 大型科技制造企业 生产计划 data | 工作流提交 → 引擎 → `plan-scenarios` 产物 | 既有 `test_mfg_story_submit_execute_and_artifact` |
| US-401 | 大型科技制造企业 算法 code_eval | 工作流提交 → 引擎 → 产物 | 既有 `test_rnd_and_rnd_story_submit_execute_and_artifact` |
| US-405 | 大型科技制造企业 算法 data | 同上 | 同上（参数化） |
| US-407 | 大型科技制造企业 算法 L3 review | 引擎 6 步 → owner adopt 403 → reviewer adopt 200 → 默认 MR host=git.internal repo=team/repo → 分发触发 | `test_us407_rnd_high_clearance_review_defaults_to_mr` |

> 边界说明：MCP/LLM/对象存储为内存 fake（与既有生产 e2e 一致）；“可执行”指真实的 API、
> 注册表、DAG 引擎、共享步骤库与领域 handler，不含外部 SaaS 的真实网络调用。

## 5. 本轮断链修复（6 项）

1. **裸分发目标提交 400（17 个 WorkflowDef）**：`git_push` 从 `repo_url/repo/mr_ref.repo` 推导默认 MR，
   `file_sync` 补默认前缀，webhook 必须显式；示例提交失败集 22→5，且剩余 5 个是真实信息缺失。
2. **code_dev 用户意图丢失**：平台 `instruction` 经适配器进入 runtime params，并进入 LLM prompt；
   US-101/106 的补测/改造要求不再被静默丢弃。
3. **classify/extract 未脱敏**：legacy 适配自动前置 `pii_mask`，US-233 手机号/邮箱不进入产物。
4. **北极星口径**：新增 `delivered`/`delivery_adoption_rate` 与 `adopted_hours_saved`/
   `candidate_hours_saved`；被驳回/未审任务不再虚增“节省人时”，旧字段保留兼容。
5. **契约缺口**：`api-contract.json` 新增 workflows/approvals/distributions 8 端点 + 4 schema，
   后端契约测试断言到字段级。
6. **示例 repo_url 不可解析**：`code-review-mr` 及所有 repo_url 字段生成真实可解析示例，
   工作流向导可直接提交。

## 6. 价值评估

### 6.1 第一梯队（已可兑现，建议作为楔子）
- **US-201/233/210**：doc/data/周期报告，提交→执行→采纳→反馈闭环最短；单次节省 0.5–6 人时，
  周/月频。US-233 的分类+PII 已可直接用于客服夜班。
- **US-301/333/401/405**：大型科技制造企业 定义完整、领域 handler 有确定性计算；修好入口后
  P0 快照类故事已能产出可审报告。
- **US-407**：Q2 代码 Review 楔子；L3 独立审核 + 默认 MR + 分发回执已闭环，是采纳率数据的第一来源。

### 6.2 第二梯队（结构可执行，语义待真实化）
- **US-101/106/111/116/131/141**：通用模板/legacy handler 可提交，但真实补丁质量、模型评测、
  SAST/flaky triage 仍依赖 P1 真实执行适配器（US-102 的 `command` 尚未进入 runtime）。
- **US-415/425/436/448**：领域 handler 为确定性/合成实现，适合做“报告草案”，不宜承诺替代工具链。

### 6.3 第三梯队（能力缺口，建议降级/补能力）
- **US-205**：平台无图像/视觉管线，P0 不成立，建议 P2。
- **US-245**：无 NL2SQL 工作流/只读执行入口，建议补 `nl2sql` 领域 handler 或先用模板人工写 SQL。
- **US-229/250**：内容多渠道/董事会材料依赖外部渠道与多源连接器，建议保留“草稿”定位。
- 38 条 US-2xx 未建第一类定义，但可按任务类型走通用模板；不建议为每条硬造 WorkflowDef。

### 6.4 组织价值
- TL/QAL（US-149/150/151/154/155）的团队派单/抽检仍缺团队视图；本轮未扩大范围，
  但审核 queue 已支持 reviewer 与 owner 分离，为团队审核打下 ACL 基础。

## 7. 剩余缺口（按优先级）

| 优先级 | 缺口 | 影响故事 | 建议 |
|---|---|---|---|
| P0（能力） | US-245 无 NL2SQL/只读取数入口 | US-245 | 新增 `nl2sql` 领域 handler（LLM 生成 SQL + 只读守卫 + 截断）或明确降级 |
| P0（能力） | US-205 无视觉/图像处理 | US-205 | 降 P2，待视觉模型/图像产物管线 |
| P1 | US-102 `command/repo_url` 未进入 code_eval runtime | US-102/111 | 新建 git_clone→code_run→report WorkflowDef，或扩展 code_eval 静态门 |
| P1 | 5 个工作流需显式分发目标 | US-412/416/422/426/460 | Console 选择后提示 host/repo/webhook；后端错误信息已明确 |
| P1 | 38 条 US-2xx 无第一类定义 | US-202..256 | 按价值分批：先 US-209/218/245/250 |
| P1 | L4 无提交/调度开关（Q8） | US-465 等 11 条 | 加 `TIDAL_ALLOW_L4_AGENTS` fail-closed |
| P2 | 领域 handler 合成/确定性实现 | 大型科技制造企业 算法/固件 | 分阶段接真实模型网关/编译农场/HIL，并在产物标注 |
| P2 | TL/QAL 团队视图、团队抽检 | US-149/150/151/154/155 | RBAC 团队聚合读 + 抽检 API |

## 8. 验证证据

| 验证 | 结果 |
|---|---|
| 全量后端 `pytest tests -p no:warnings -o addopts="" -q` | **3525 passed, 47 skipped, 0 failed** |
| 真实 PG/Redis `pytest tests/integration` | **75 passed, 1 skipped, 0 failed** |
| `pytest tests -m integration`（真实 PG） | **42 passed, 1 skipped, 0 failed** |
| agent-runtime `pytest agent-runtime/tests` | **949 passed, 1 skipped, 0 failed** |
| 工作流目录/示例提交 sweep | 150 条；失败集精确为 5 个需显式目标的定义 |
| 代表性故事 e2e | 9 条（§4） |
| ruff / alembic | 全绿 / 单一 head `0016_task_approvals` |

## 9. 结论

276 条故事不再是“只有声明层”：**153 条有第一类执行入口，9 条代表性故事在本轮真实
API + 引擎 + handler 下端到端跑通**；提交→执行→审核→采纳→分发→反馈→度量主链在
进程内闭合。价值最高的剩余工作不是再写 YAML，而是三条能力缺口（NL2SQL、视觉、真实编译）
与团队视图；建议按 §7 排序推进。