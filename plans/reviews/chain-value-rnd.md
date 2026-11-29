# 研发类（US-1xx / 大型科技制造企业 US-4xx）任务工作链条与价值审查

> 审查对象：`plans/usecases/personas-and-tech-roles.md`（US-101..157，57 条）、
> `plans/usecases/rnd-type-rnd.md`（US-401..466，66 条）共 **123 条研发类故事**。
> 审查基准：`plans/specs/13-workflow-framework.md`、`13b-rnd-workflows.md`、
> `14-product-decisions.md`（核心循环：夜间批量 → 用户自主审核 → 采纳 → 分发 → 用户度量反馈）。
> 代码实证：`platform/services/{scheduler,runner,distributor,apiserver}/`、
> `agent-runtime/workflows/{rnd,code_review}.yaml`、`agent-runtime/domain_handlers/rnd/`、
> `agent-runtime/tidal_runtime/`、`platform/tidal/workflow.py`。
>
> 方法：静态阅读全链 + 实际加载工作流注册表 + 用脚本验证“提交契约参数”对“运行时 handler 参数”。
> 事实校验：`build_workflow_host()` 实际加载 **136 个 WorkflowDef 且全部通过 DAG/ handler 校验**；
> 提交参数与运行时参数 5/5 类型互不兼容（详见 P0-1）。
> 局限：未在真实 K8s/集群上跑端到端；结论基于代码与可执行校验。

---

## 1. 结论摘要

**整体判断：工作流“声明层”完成度高，但“用户可提交 → 可执行 → 可审核 → 可采纳分发”的生产链在路上断了 3 处硬断点，导致 123 条研发故事在当前代码下基本无法被真实用户端到端跑通。**

- **做得好**：135/136 个 WorkflowDef 结构完整、DAG 可拓扑排序、handler 全覆盖；
  共享引擎具备检查点（sha256 + previous 回退）、drain/resume、重试、审批挂起、产物收集；
  审核工作台是登录默认首页（`console/src/router.tsx:42`），采纳强制 MR-only、文件类自动同步
  （`review_service.py:476-504`），反馈/采纳率/人时/showback API 齐全。
- **硬断点（P0）**：
  1. **提交契约与运行时 handler 参数契约互不兼容**：apiserver 接受 `repo_url/instruction/source_uri` 等，
     沙箱 handler 要求 `targets/snapshot_uri/inputs/target` 等，`extra=forbid` 直接 5/5 校验失败 → 任务必然 FAILED。
  2. **123 条故事对应的 WorkflowDef 没有任何用户可达的提交入口**：apiserver 无 `/workflows` 目录、
     无 `workflow_id` 透传，`TaskCreateBody` 是 5 种强类型 params（禁止额外键），工作流目录实际是“死代码”。
  3. **批量子任务 / 父子任务 / 矩阵语义完全缺失**：`Task` 无 parent/batch 字段，无批量端点，
     引擎只解析 `fan_out` 不执行；US-101/103/106/111/149/425 等 P0 批量故事无法表达。
  4. **代码类“采纳 → MR”默认断链**：WorkflowDef 的 `distribution` 没有写入 task.params，
     `adoption_distribution` 仅 review 类型可传且无默认 → 采纳代码产物不建 MR（与 Q4 冲突）。
  5. **审核卡片没有可审内容**：`task:artifacts:*` 缓存没有任何生产者，
     diff/预览恒为空、AI 自评恒为通用模板文案，只剩一个 `s3://...manifest.json` 路径。
- **价值现状**：文档/报告类故事（US-137/450/456/457/458 等）价值路径最短、最接近可用；
  代码/固件/算法类故事因 1/3/4/5 断点，当前实现只能提供“结构化的夜间报告占位”，
  真实算力价值（评测、编译、HIL、MR）尚未落地。

---

## 2. 端到端链基准（期望链 vs 实现链）

| 阶段 | 期望（故事 + 13/14 规范） | 代码实证 | 状态 |
|---|---|---|---|
| C1 提交 | 模板/工作流选择、矩阵展开、params_schema 校验、幂等 | `apiserver/routers/tasks.py:94`；`task_submit.py`；`schemas/tasks.py:48-88` | ⚠ 无工作流入口；参数契约错位 |
| C2 准入 | 窗口 + headroom + DRF + 配额 + 父子预检 | `scheduler/loop.py:193`、`admission.py` | ✅（父子预检缺失） |
| C3 沙箱执行 | ADMITTED → WorkflowDef → DAG | `runner/reconciler.py:218`；`tidal_runtime/main.py:342`；`workflow_host.py:191` | ⚠ 工作流不可达，退化到 legacy handler；legacy 参数也不匹配 |
| C4 检查点 | 步骤级 + 子粒度（per board/file/eval-set） | `workflow_engine.py:487-506`；`workflow.py:220-224` | ⚠ 仅步骤级；`ckpt: per board` 只是字符串元数据 |
| C5 产物 | manifest + 每产物可预览 | `artifact_collect.py`；`runner/artifacts.py`；`review_service.py:627` | ⚠ manifest 可写；审核侧缓存无生产者 |
| C6 审核 | 产物级卡片：diff/预览 + AI 自评 + 风险 | `review_service.py:99-138`；`console/.../ReviewCard.tsx` | ⚠ 仅 URI 与通用自评 |
| C7 采纳 | 采纳/改后采纳/驳回重跑 | `review_service.py:160-290` | ✅ 状态机完整；改后采纳未分发编辑内容 |
| C8 分发 | 代码 MR-only / 文件自动同步 | `review_service.py:476-534`；`distributor/service.py` | ⚠ 代码类默认不建 MR；工作流 distribution 不落地 |
| C9 反馈 | 人时自评/质量/有用性/建议 | `feedback_service.py`；`routers/feedback.py` | ✅ |
| C10 度量 | 采纳率 + 节省人时 + showback | `metrics_service.py:112-142` | ⚠ 采纳率分母与 Q3 定义冲突 |

---

## 3. 代表性故事链追踪（18 条，覆盖 12 类角色 + 大型科技制造企业 5 域）

> 记号：✅ 通；⚠ 可用但残缺；❌ 断链。链阶段按 §2 的 C1..C10。

### 3.1 通用技术岗（US-1xx）

#### 追踪 1｜US-101 后端｜批量补单测并产出可审阅补丁（P0）
- 期望链：12 个类 → 12 子任务（父任务汇总）→ 夜间执行 → 逐类 patch+coverage → 次日审阅合并。
- 实证：提交只有单任务模型（`tidal/models.py:94-130` 无 parent/batch）；无批量/矩阵端点
  （`routers/tasks.py` 仅单任务 CRUD）；引擎 `fan_out` 仅存在于适配数据结构（`workflow_engine.py:939,981`），
  无展开执行；`ckpt: "per class"` 不会产生子检查点（`workflow_engine.py:487-506`）。
- C1 ❌（无父子/矩阵） C3 ⚠ C4 ❌ C5 ⚠ C6 ⚠ C7 ✅ C8 ⚠
- 合理性：不符合“批量清单 + 父任务视图 + 仅重跑失败项”的真实补测习惯（回退到 12 次手工提交）。
- 价值：即使执行，审核卡片无 patch/diff 内容（P0-5），只剩 manifest 路径；价值基本落空。

#### 追踪 2｜US-102 后端｜夜间全量编译与静态检查（P0）
- 期望：20:05 定时拉主干 SHA → 编译/静态分析 → 分级报告 + IM 链接；同 SHA 幂等。
- 实证：`est_duration_s`/deadline/幂等在 apiserver 成立（`task_submit.py` 幂等锁）；
  但提交参数 `repo_url/ref/instruction` 与 runtime `CodeEvalParams(suite, snapshot_uri, ...)` 不匹配
  （`handlers/code_eval/params.py:13-26`），`main.py:98` 直接 fatal。
- C1 ⚠ C3 ❌ C5 ⚠ C6 ✅（console） C7 ✅ C10 ⚠
- 合理性：定时触发、通知、幂等设计合理；但“报告可点开”依赖产物缓存，实际为空。
- 价值：故事本身 ROI 高（站会前拦截回归），一旦 C1/C3 修好即可成为首个可用楔子。

#### 追踪 3｜US-103 后端｜依赖升级与迁移矩阵（P1）
- 期望：`仓库列表 × 目标版本 × 规则集` → 12 子任务 → 逐仓 patch/rollback → 按风险评审。
- 实证：无矩阵展开（同追踪 1）；`rollback.sh` 由 handler 产出属合理设计；制品库凭据走 fetch_context，
  凭据不进沙箱（`fetch_context.py`）——这一点符合安全要求。
- C1 ❌ C4 ❌ C6 ⚠（代码 patch 采纳无默认 MR） C8 ⚠
- 价值：矩阵是“省人时”的核心杠杆；当前退化为逐仓库手工提交 + 手工建 MR，价值折损大。

#### 追踪 4｜US-106 前端｜批量 codemod 与类型修复（P0）
- 期望：3 包 420 处替换 → 按包 patch + `tsc --noEmit` 校验 → 按包检查点。
- 实证：param 契约错位（`CodeDevParams` runtime 要求 `mode/targets/snapshot_uri`）；
  `ckpt: per package` 无子检查点；产物为 patch，但审核侧无 diff 内容；采纳不默认建 MR。
- C1 ❌ C3 ❌ C4 ❌ C5 ⚠ C6 ⚠ C8 ⚠
- 合理性：codemod 批量 + 构建校验步骤 DAG 合理；缺“剩余未修复清单”的结构化汇总接口。
- 价值：高频、易度量，修好 C1/C4/C8 后是高价值场景。

#### 追踪 5｜US-111 算法/ML｜夜间批量模型评测（P0）
- 期望：`5 prompt × 3 评测集` → 15 组指标 + 置信区间 + 失败样本排除 + 抢占不重复计费。
- 实证：runtime `CodeEvalParams(suite="model_eval")` 存在，但 apiserver 参数不匹配；
  评测 handler `model_eval` 输出 `provenance: "synthetic"`（`handlers/algorithm.py:43-44`），
  `aggregate_eval` 见 synthetic 即判 `MANUAL_REVIEW`，不产生真实 PASS/BLOCKED（`algorithm.py:79-83`）。
- C1 ❌ C3 ❌ C4 ⚠（仅评测集级） C6 ⚠ C10 ✅
- 合理性：矩阵/失败单列/门禁结论置于报告首行的设计是对的；但缺真实模型网关调用与数据集上下文。
- 价值：结构性价值高，实际“可比指标”价值未实现（合成指标不可用于决策）。

#### 追踪 6｜US-116 / US-117 测试｜PR diff 生成用例 / flaky 归因（P0）
- 期望：diff + 现有用例索引 → 用例草案；120 条失败 → 三分类 + 证据。
- 实证：无“回写测试平台”写入端（US-117 #4 标 P1 可接受）；flaky handler 有确定性分类；
  runtime `ReviewParams` 要求 `target/inputs`，apiserver 传 `source_uri/rules` → 校验失败。
- C1 ❌ C3 ❌ C5 ⚠ C6 ⚠
- 合理性：以 diff/日志为输入的 DAG 合理；缺“已有用例去重索引”的真实上下文获取（context_refs 可补）。
- 价值：QA 的 triage 场景 ROI 高，但当前无法执行。

#### 追踪 7｜US-126 / US-127 运维/SRE｜告警风暴归因 / 夜间巡检（P0）
- 期望：SRE 必须有“夜间立即执行”的紧急通道（故事 §4.6 明确），巡检固定截止。
- 实证：scheduler 只有内部 `emergency_preemption`（SLO 抢占，`scheduler/events.py:150`），
  没有面向用户的“高优先级 + 窗口豁免 + 审计”队列；所有任务仍受窗口 gate（`loop.py:193`）。
- C1 ⚠（无紧急通道） C2 ❌（窗口一刀切） C3 ⚠ C6 ✅
- 合理性：巡检/归因放夜间合理；但“故障处置必须现在跑”的核心差异未建模，SRE 采纳意愿会低。
- 价值：巡检类（报告）价值中高；紧急通道缺失使 SRE 场景不完整。

#### 追踪 8｜US-131 安全｜全仓 SAST triage（P0）
- 期望：5000 条 → 确认高危/待确认/误报；密钥掩码；共性修复建议。
- 实证：`ReviewHandler` 具备 PII 脱敏、证据收集、规则化 findings（`handlers/review/handler.py`）；
  但 apiserver/runtime 参数不匹配；审核卡片只显示 URI；无“回写 SAST 平台”端（故事未强制 P0）。
- C1 ❌ C3 ❌ C5 ⚠ C7 ✅
- 合理性：只读 + 脱敏 + 证据链设计符合安全工程师习惯。
- 价值：可把 1.2 万条压到 200 条，ROI 极高；但仍卡在执行链。

#### 追踪 9｜US-137 架构｜ADR 草稿与历史决策检索（P0）
- 期望：背景/约束 → 检索历史 ADR → `adr-draft.md` + 引用。
- 实证：doc 类任务采纳时自动 `file_sync`（`review_service.py:497-500`），链最短；
  但 runtime `DocParams` 要求 `template/sources`，apiserver 传 `input_uris/doc_kind` → 校验失败；
  doc handler 有 `write_manifest`，产物可入库。
- C1 ❌ C3 ❌ C6 ✅ C7 ✅ C9 ✅ C10 ✅
- 合理性：文档型任务不需要复杂执行，最贴近“夜间产出 → 早晨看”的体验。
- 价值：**当前最可能被点亮的高价值故事**（修 C1/C3 即可端到端）。

#### 追踪 10｜US-141 / US-142 DBA｜慢查询与索引建议 / Schema 影响（P0/P1）
- 期望：只读副本、统计信息、无数据行；可回滚 DDL。
- 实证：data handler 有只读 SQL 守卫（`handlers/data/sql_guard.py`）；参数契约不匹配；
  “只读副本短时令牌”依赖 MCP 连接器（P0 用脱敏快照降级，合理）。
- C1 ❌ C3 ❌ C5 ✅（报告） C6 ✅
- 合理性：只读、统计值、可解释建议贴合 DBA 诉求。
- 价值：中高；审核只读报告，采纳分发报告即可。

#### 追踪 11｜US-146 移动端｜双端依赖升级与构建配置（P0）
- 期望：iOS/Android 版本一致性 + 可解析升级 patch；Linux 沙箱不能建的平台标“仅静态检查”。
- 实证：故事明确要求“不能伪造构建成功”，但共享引擎/运行时不区分平台能力，
  也没有“仅静态检查”状态投影；参数契约不匹配。
- C1 ❌ C3 ❌ C5 ⚠ C6 ⚠
- 合理性：“不伪造”的验收标准很好；实现层缺平台能力矩阵与结果标注。
- 价值：中高；当前会给出误导性“成功”。

#### 追踪 12｜US-149 / US-150 / US-151 技术主管｜团队派单 / 大盘 / 抽检（P0/P1）
- 期望：5 人 × 4 仓 = 20 子任务、团队视图、跨人产物回收与抽检。
- 实证：`Task.owner_uid` 单属主；review queue 硬编码 `task.owner_uid != principal.uid: continue`
  （`review_service.py:112-117`），**TL 看不到成员产物**；`_owned_succeeded` 同样 owner-only
  （`review_service.py:559-565`）；无团队任务视图 API（metrics/showback 仅 tenant-admin）。
- C1 ❌ C6 ❌（团队审核） C10 ⚠（团队大盘缺失）
- 合理性：与“团队模板是任务契约”的定位冲突；TL 核心诉求（统一回收、抽检、配额取舍）无入口。
- 价值：组织级价值最高的一类，当前完全未落地。

### 3.2 大型科技制造企业研发（US-4xx）

#### 追踪 13｜US-401 CV 算法｜批量模型评测（P0）
- 期望：4 权重引用 × 6 评测集 → 24 行指标；权重哈希校验；抢占复用已完成组合。
- 实证：`US-401.yaml` DAG 合理（fetch → verify_ref_hash → model_eval → aggregate → collect）；
  registry 加载通过；但 `model_eval` 为合成指标（`algorithm.py:25-50`），
  `verify_ref_hash` 只做格式/哈希一致性，不加载权重；`ckpt: per weight×eval_set` 无子检查点。
- C1 ❌（工作流不可提交） C3 ⚠（结构真、计算假） C4 ❌ C6 ⚠
- 合理性：**数据/权重不出域**、只传引用与哈希的设计完全符合大型科技制造企业约束（故事 §5）。
- 价值：合规价值高，决策价值未实现（合成 mAP 不可用）。

#### 追踪 14｜US-402 / US-404 SLAM / 规划｜回放回归 / 仿真批量（P0）
- 期望：rosbag/场景库域内挂载 → ATE/RPE/成功率 → 阻断项。
- 实证：`slam_replay`、`planning_sim` 为确定性合成（`algorithm.py:112-320`）；
  context_refs 用 `mount=ro` 符合“原数据不出域”；同样不可提交、无子检查点。
- C1 ❌ C3 ⚠ C4 ❌
- 合理性：场景/数据集隔离、失败场景单列、原始数据不复制，DAG 合理。
- 价值：结构合理但真实精度回归价值未落地。

#### 追踪 15｜US-407 算法团队｜域内 MR review（P0，核心楔子之一）
- 期望：读域内 MR diff → 域内模型分析 → 结构化意见 → P1 回写 MR；不读权重字节。
- 实证：`US-407.yaml` 有 `weight_path_guard` + `algo_mr_review` + `llm_infer`；
  `distribution: [console, git_push]`，但采纳不建 MR（P0-4）；审核卡片无 diff（P0-5）；
  runtime `review` handler 参数与 apiserver 不匹配；`git_push` 为 bare kind，缺 host/repo。
- C1 ❌ C3 ❌ C6 ❌ C7 ⚠ C8 ❌
- 合理性：权重路径只校验哈希不读内容，符合“权重不出域”；line-level 意见需回写 MR 才省人时。
- 价值：**Q2 楔子场景**，当前链路最关键的断点集合；修 P0-1/2/4/5 价值最高。

#### 追踪 16｜US-415 / US-425 固件｜夜间全量编译 / 多芯片矩阵（P0）
- 期望：6 板型编译 + MISRA 增量；多芯片×板型×配置父子任务；License 不足 QUEUED(非失败)。
- 实证：`firmware_build_matrix` 不调用真实工具链，只 `crypto_hash` 生成“artifact”
  （`handlers/software.py:31-75`）；`expand_matrix` 只在单任务内展开，不产生平台子任务；
  无“License 排队”状态投影。
- C1 ❌ C3 ❌ C4 ❌ C5 ⚠
- 合理性：按板型分组、只列新增 MISRA、同 SHA 幂等，DAG 设计正确。
- 价值：固件工程师最痛的“六板型串行编译”未真正被替代。

#### 追踪 17｜US-441 / US-450 / US-452 硬件/验证｜BOM 合规 / 测试报告 / 外场脱敏（P0）
- 期望：BOM 规则扫描、报告多格式、外场数据脱敏且原始数据不复制。
- 实证：三类均为 doc/data/review 报告输出，采纳时文件类自动同步
  （`review_service.py:497-500`），链最短；但 handler 为确定性规则/合成，
  US-452 的“原始图不复制”在 handler 里是元数据处理（符合），只是不执行真实脱敏。
- C1 ❌ C3 ⚠ C6 ✅ C7 ✅ C9 ✅
- 合理性：报告 + 证据 + 人工确认的定位非常契合这些岗位；DAG 合理。
- 价值：**当前 ROI 最高的 US-4xx 组**（合规报告、测试报告），修复 C1/C3 即可用。

#### 追踪 18｜US-460 / US-465 安全/涉密｜外发扫描 / 涉密租户隔离（P0）
- 期望：DLP/SIEM → 双人审批 gate → 阻断/放行；涉密四眼审批、独立租户/存储/KMS/审计。
- 实证：`approval_gate` 有 HMAC 令牌与审批记录（`approval_gate.py`），但：
  1) 控制面**没有工作流审批 API**（`routers/credentials.py:199` 只服务凭据审批），
     沙箱默认 `InMemoryApprovalStore`/文件存储，控制面无法批准 → 任务反复 suspend/requeue；
  2) `US-460.yaml:65-69` 的 approvers 是 `{role: ...}` 映射，
     `_approvers` 会 `str(dict)` 成伪 uid，审批人身份与通知都失真；
  3) `US-465.yaml` `clearance: L4` 与 Q8“初期 L4 不跑 agent”直接冲突（`14-product-decisions.md:32`）。
- C1 ❌ C3 ⚠ C8 ❌（审批断链） C10 ⚠
- 合理性：双人/四眼审批、只留哈希元数据的方向正确；但审批闭环不可用。
- 价值：合规底线价值最高，但当前是“最不可能跑通”的一组。

---

## 4. 完整性与合理性评估

### 4.1 链条完整性矩阵（按角色类别）

| 类别 | 代表故事 | 提交 | 执行 | 检查点 | 产物可审 | 采纳分发 | 反馈度量 | 断链点 |
|---|---|---|---|---|---|---|---|---|
| 后端 | 101/102/103 | ❌/⚠ | ❌ | ❌ | ⚠ | ⚠ | ✅ | 批量、参数契约 |
| 前端 | 106/108/110 | ❌ | ❌ | ❌ | ⚠ | ⚠ | ✅ | 参数契约、diff |
| 算法 ML | 111/112/113 | ❌ | ⚠ | ⚠ | ⚠ | ⚠ | ✅ | 参数契约、合成指标 |
| 测试 | 116/117/119 | ❌ | ❌ | ⚠ | ⚠ | ⚠ | ✅ | 参数契约 |
| 数据 | 121/122/123 | ❌ | ❌ | ⚠ | ✅ | ✅ | ✅ | 参数契约 |
| SRE | 126/127/129 | ⚠ | ⚠ | ⚠ | ⚠ | ✅ | ✅ | 紧急通道 |
| 安全 | 131/132/133 | ❌ | ❌ | ⚠ | ⚠ | ⚠ | ✅ | 参数契约 |
| 架构 | 136/137/139 | ❌ | ❌ | ⚠ | ✅ | ✅ | ✅ | 参数契约 |
| DBA | 141/142/143 | ❌ | ❌ | ⚠ | ✅ | ✅ | ✅ | 参数契约 |
| 移动端 | 145/146/147 | ❌ | ❌ | ⚠ | ⚠ | ⚠ | ✅ | 参数契约、平台能力 |
| TL | 149/150/151 | ❌ | — | — | ❌ | — | ⚠ | 父子/团队视图 |
| QAL | 154/155/157 | ❌ | ❌ | ⚠ | ✅ | ✅ | ✅ | 参数契约 |
| 大型科技制造企业算法 | 401/402/404/407 | ❌ | ⚠ | ❌ | ⚠ | ⚠/❌ | ✅ | 工作流入口、子检查点 |
| 大型科技制造企业固件 | 415/418/425 | ❌ | ⚠ | ❌ | ⚠ | ⚠ | ✅ | 真实编译、父子 |
| 大型科技制造企业硬件 | 436/441/443 | ❌ | ⚠ | ⚠ | ✅ | ✅ | ✅ | 参数契约 |
| 大型科技制造企业验证 | 446/448/450/452 | ❌ | ⚠ | ⚠ | ✅ | ✅ | ✅ | 参数契约 |
| 大型科技制造企业支撑 | 454/459/460/465 | ❌ | ⚠ | ⚠ | ⚠ | ⚠/❌ | ✅ | 审批闭环、L4 |

### 4.2 合理性 — 是否符合角色真实工作习惯

**设计合理的部分（值得保留）**
1. **算法/固件/安全数据不出域**：context_refs 用 `mount=ro`、`meta_only=true`、`ref_only=true`，
   权重只传哈希、只校验路径（US-401/407/408/414），与 13b §5 数据主权高度一致。
2. **只列“新增”问题**：US-415 只列新增 MISRA、US-407 按文件、US-403 簇样本不足标注，
   避免历史噪音淹没结论，贴合工程习惯。
3. **失败/未知不伪造**：多故事明确“无法判定/需人工确认/样本不足”，handler 用 `MANUAL_REVIEW`、
   `manual_confirm`、`missing_sources` 表达，方向正确（`aggregate_eval`、`milestone_risk_scan`）。
4. **审批与分发分离**：采纳前不交付（`adoption_distribution` 设计）、代码强制 MR（create_mr），
   符合“监督式交付”和 Q4。
5. **文件类自动同步**：doc/data 采纳即同步用户空间 + IM，符合 Q14，体验闭环短。

**不合理的部分**
1. **批量语义缺失**（P0-3）：BE/FE/ML/TL 的真实工作 unit 是“清单/矩阵/批次”，平台只接受单任务；
   这让 US-101/103/106/111/149/425 退化为大量手工提交，违背“多小任务合并成一夜”的初衷。
2. **审核卡片不可审**（P0-5）：代码 review 的核心是 diff + 行号，当前卡片只有 `s3://...manifest.json`；
   文档类虽能拿到文本预览（若缓存有），但缓存无生产者，实际也没有。
3. **算法评测缺数据集/端点上下文**：故事要求“评测集版本 + prompt 哈希 + 模型的端点”，
   但 handler 合成指标、未真正调用模型网关（仅部分 handler 可选调用 LLM），可比性无法体现。
4. **固件 CI 缺制品/工具链**：US-415/425 要求真实编译与 HIL，当前只生成哈希占位；
   “License 不足 → QUEUED(非失败)”也没有调度状态映射。
5. **TL/QAL 团队视角缺失**：owner-only 审核与“团队派单、抽检、go/no-go 汇总”矛盾（P1-6）。

### 4.3 价值评估 — 是否真正节省人时/提升质量

| 价值维度 | 结论 |
|---|---|
| 节省人时（实际） | 文档/报告类（US-122/137/450/456/457/458）最接近；代码/固件/算法类当前只节省“写报告框架”的人时，未替代核心劳动 |
| 质量提升 | 规则化 triage（SAST/flaky/MISRA delta/合规扫描）方向正确，但执行链断 |
| 采纳率闭环 | API/前端/指标齐全；但采纳率分母定义与 Q3 冲突（P1-5），且大量任务根本到不了 SUCCEEDED |
| 反馈反哺 agent | feedback 存储/展示齐全；`suggestions` 只进审计，无消费方（P2-4） |
| 组织价值（TL/QAL） | 未落地（团队视图/抽检/门禁聚合无入口） |

**价值高但当前断链**：US-102、US-111、US-131、US-401/402/404、US-407、US-415/425、US-460。
**价值中等且较易点亮**：US-137、US-141、US-450、US-452、US-441。
**价值偏低/过度设计（建议降优先级）**：US-110（设计稿转组件）、US-140（技术选型调研）、
US-410（专利交底）、US-440（天线仿真）、US-463（经验检索）、US-466（资产台账）——
这些依赖强外部上下文、产出主观、难以稳定度量采纳率。

---

## 5. 断链缺陷清单（P0–P3）

### P0（阻断主链，必须先修）

**P0-1 提交契约与运行时 handler 参数契约不一致（必 FAILED）**
- 证据：`platform/services/apiserver/schemas/tasks.py:48-88`（`repo_url/ref/paths/instruction`、
  `source_uri/rules/output_format`、`input_uris/doc_kind`）vs
  `agent-runtime/tidal_runtime/handlers/{code_dev,code_eval,review,doc,data}/params.py`
  （`mode/targets/snapshot_uri`、`suite/dataset_uri`、`target/inputs`、`template/sources`、`operations/input_uri`）。
  校验入口 `agent-runtime/tidal_runtime/main.py:98` 直接 `handler.validate_params(spec.params)`，
  `HandlerParams.extra="forbid"`（`handlers/base.py:45`）。
- 实证：脚本对 5 种 task_type 用 apiserver 合法参数调用 runtime 参数模型，**5/5 失败**。
- 影响：所有 123 条故事 + 5 个零代码模板都跑不通；`scripts/demo_code_review.sh` 用内存栈
  `stack.write_manifest` 绕过，未覆盖真实沙箱。
- 修复：以 WorkflowDef `params_schema` 为唯一事实源，apiserver 生成/复用同一 schema；
  增加 submit→handler 的显式参数映射层；补“提交契约 ↔ handler 契约”契约测试（当前缺失）。

**P0-2 135 个 WorkflowDef 无任何用户可达的提交入口**
- 证据：`platform/services/apiserver/app.py:259-289` 无 workflow 路由；
  `schemas/tasks.py:154` 是 5 种强类型 params 的判别联合；
  `agent-runtime/tidal_runtime/workflow_registry.py:97-100` 只从 `params.workflow_id/template` 路由；
  但 `CodeDevParams/CodeEvalParams/...`（`extra="forbid"`）禁止 `workflow_id` 与工作流专属参数。
  与 spec 13 §7（`13-workflow-framework.md:101-103` 要求 `/api/v1/workflows` + 提交校验）不符。
- 影响：US-101..466 的工作流是“可加载但不可提交”的死代码；实际只跑 legacy handler（也因 P0-1 失败）。
- 修复：实现 `/api/v1/workflows` 目录与 `workflow_id` 提交；按 WorkflowDef `params_schema` 校验；
  模板目录与工作流目录合一；console 模板选择器接入。

**P0-3 批量子任务 / 父子任务 / 矩阵语义缺失**
- 证据：`platform/tidal/models.py:94-130` `Task` 无 parent/batch；`routers/tasks.py` 仅单任务端点；
  `workflow_engine.py:939,981` `fan_out` 仅透传，`_run_step` 不展开；`StepDef.fan_out` 从未被执行。
- 影响：US-101（12 子任务）、103（12）、106（3 包）、111（15）、149（20）、425（芯片×板型×配置）
  的验收标准（父子任务、按子项检查点、仅重跑失败项）全部不可满足。
- 修复：Task 增 `parent_id/batch_id`；提交时矩阵展开服务；父任务聚合视图/失败重排；
  review 产物按父任务分组。

**P0-4 代码类“采纳 → MR”默认断链**
- 证据：`review_service.py:476-504` 只从 `params.adoption_distribution` 或 `params.distribution` 取目标；
  WorkflowDef 的 `distribution`（如 `US-407.yaml:78-80`、`code_review.yaml:78-80`、`US-416` 等 20 个含 git_push/file_sync）
  在提交时**没有写入 task.params**（`task_submit.py` 只存模板值；引擎 `_task_with_distribution`
  仅在运行态内存副本，`workflow_engine.py:1097-1106`，不回写 DB）；
  `CodeDevParams/CodeEvalParams` 不接收 `adoption_distribution`（`schemas/tasks.py:48-70`）。
- 影响：采纳代码产物 → `normalised` 为空 → 不创建 MR（除 review 类型且用户手工传 adoption_distribution）；
  与 Q4“MR-only 默认”不符，代码类价值闭环断。
- 修复：提交时把 WorkflowDef `distribution` 落入 `params.adoption_distribution`（bare kind 补 host/repo/branch）；
  代码类默认 MR 目标；凭据在提交时校验 `adoption_distribution`。

**P0-5 审核工作台没有可审内容（diff/预览为空）**
- 证据：`review_service.py:627-633` 读 `task:artifacts:<id>` 缓存；`task_inspection.py:204-209` 同；
  全仓**没有该缓存的写入方**（grep `task_artifact_cache_prefix` 仅 settings + 读取）。
  `_diff_summary`（`review_service.py:667-688`）无缓存时返回 `result at <uri>`；
  `_ai_self_review`（`691-704`）无缓存时返回通用模板句；`_document_preview` 恒 None。
  前端只展示 `diff_summary/document_preview`（`console/src/components/review/ReviewCard.tsx:77-93`）。
- 影响：Q1/Q2 核心循环“产物级卡片 + diff/预览 + AI 自评”名存实亡；
  用户看到的是 S3 路径，无法在平台内判断是否采纳。
- 修复：任务终态时把 manifest + 每产物摘要/预览/diff（受 clearance 约束）写入缓存；
  增加产物内容/签名下载端点；AI 自评落 `ai_self_review` 字段。

### P1（严重残缺，影响价值/合规，可紧随 P0 修）

**P1-1 工作流步骤级审计在沙箱缺失**
- `agent-runtime/tidal_runtime/workflow_host.py:191-197` 构造 `WorkflowEngine` 时未传 `audit`，
  故 `_audit_event` 全为 no-op（`workflow_engine.py:793-825`）。
- 影响：US-407 #4、US-408、US-414、US-459、US-460、US-465 要求“可查读了哪些文件/调了哪个端点/多少 token”，
  当前无法满足 L3/L4 可追溯。
- 修复：把审计 sink 注入沙箱引擎（批量/异步上报），或将步骤审计写入任务事件供 `/events` 展示。

**P1-2 工作流审批 gate 无控制面批准通道**
- `approval_gate` 使用 `InMemoryApprovalStore/FileApprovalStore`（`step_handlers/approval_gate.py:107-140`、
  `approval_store.py`），apiserver 仅有凭据审批（`routers/credentials.py:199`），无任务/工作流审批 API。
- 影响：US-460（P0 合规）、US-465（P0 涉密）会永久 suspend→requeue；`approvers` 用角色映射
  还会被 `str(dict)` 成伪 uid（`US-460.yaml:65-69`）。
- 修复：approval store 上移为共享仓储 + 控制面 approve/reject API；角色解析为 uid；通知审批人。

**P1-3 细粒度检查点与子项恢复未实现**
- `workflow_engine.py:487-506` 只在步骤完成时保存；`workflow.py:220-224,246-257` 的 `ckpt: per board/per file/per hour`
  仅解析成 `checkpoint_detail` 字符串，handler 内不写入子检查点（DomainHandler 无 checkpoint 调用）。
- 影响：US-101（按类）、US-111（按评测集/分片）、US-401（权重×评测集）、US-415/425（板型/单元）、
  US-440/448（按对象）的“抢占不重复计算”验收标准不成立；抢占即整步重跑。
- 修复：步骤内子检查点协议（handler 主动 `ctx.checkpoint(key, ...)`）+ 引擎恢复时跳过已完成子项；
  或真正执行 `fan_out` 为子步骤。

**P1-4 领域 handler 为确定性合成实现，真实价值未落地**
- `handlers/algorithm.py:43-44,137-138,261-265` 均标 `provenance: "synthetic"`；
  `handlers/software.py:31-75` 的“编译”只 `crypto_hash` 生成 artifact，无工具链调用。
- 影响：模型评测、SLAM 回放、规划仿真、固件编译、HIL、FPGA 时序等核心价值是占位；
  用户采纳的是“看起来合理”的报告，存在误导风险（虽 `aggregate_eval` 会降级 MANUAL_REVIEW）。
- 修复：分阶段接入真实执行适配器（模型网关批量推理、编译农场、HIL/EDA、数据平台只读）；
  在产物与 UI 显式标注“合成/仿真数据”，避免被当成真实结论。

**P1-5 采纳率分母与产品决策 Q3 冲突**
- `metrics_service.py:112-142`：`adoption_rate = adopted/(adopted+rejected)`，pending 不计；
  但 Q3 定义为 `approve/总交付`（`14-product-decisions.md:27`），spec 15:36 又写成前者。
- 影响：只采纳 1 个、其余 99 个从不审核，采纳率仍是 100%，北极星失真。
- 修复：分母用“已交付（SUCCEEDED 且有产物）”，同时给出“已决策采纳率”双指标；
  统一 14/15 两处定义。

**P1-6 TL/QAL 团队视角缺失**
- review queue/detail 均 owner-only（`review_service.py:112-117,559-565`）；
  团队大盘/抽检/门禁无 API（metrics showback 仅 tenant-admin）。
- 影响：US-149/150/151/154/155 的团队派单、产物回收、抽检评分、go/no-go 聚合无入口。
- 修复：RBAC 增加 team-lead/qa-lead 的团队聚合读与抽检 API；review 支持按组织单元过滤。

**P1-7 “改后采纳”不分发编辑内容**
- `review_service.py:189-204` 的 `edited_artifact` 只写入 `ReviewAction`/审计；
  `_normalised_adoption_task`/`_distribute` 不读取它。
- 影响：用户手工修改后采纳，分发的仍是原始产物——与“人工修改后采纳”语义不符。
- 修复：edited artifact 落对象存储并替换 distribution 源；版本化原/改后产物。

**P1-8 SRE 紧急通道未建模**
- 仅有内部 SLO `emergency_preemption`（`scheduler/events.py:150-172`），无用户“窗口豁免 + 高优先级 + 审计”队列。
- 影响：US-126/127 及 SRE 画像中“必须现在跑”的诉求无法满足。
- 修复：增加 emergency 提交标志/独立队列 + 窗口豁免 + 双人审计。

**P1-9 WorkflowDef 的 bare 分发目标缺 host/repo**
- `workflow_registry.py:399-430` 明确 大型科技制造企业 只声明 kind，host/repo/branch 需提交时带；
  但提交契约无承载字段（P0-4）。
- 影响：即便修 P0-4，`git_push` 仍无法定位仓库/分支。
- 修复：提交/模板补齐分发目标；或按 repo 参数自动推导 host/repo/branch。

### P2（影响体验/可扩展/治理，排期修）

- **P2-1 审核队列全表扫描**：`review_service.py:112` + `task_queries.py:12-24` 每请求加载全部 SUCCEEDED，
  再在 Python 过滤 owner/风险/产物；1000 并发下不可扩展。改为 DB 级 owner/state/risk 分页。
- **P2-2 AI 自评与风险标记粗粒度**：`_ai_self_review` 通用文案；`_risk_level` 由 task_type/data_level 粗推，
  WorkflowDef 未输出 `risk_level/severity` 到任务。建议工作流产出结构化 risk 并落库。
- **P2-3 驳回重跑与工作流 schema 冲突**：`_rerun_plan` 注入 `rerun_of/review_feedback`
  （`review_service.py:394-430`），与 `params_schema` 严格校验冲突；且无 parent 关联。建议显式 `rerun_of` 字段。
- **P2-4 反馈 suggestions 无消费方**：`feedback_service.py` 仅存审计/记录；无 agent 改进管线（Q19）。
- **P2-5 批次级通知摘要缺失**：仅逐任务 notify（`workflow_engine.py:766-791`），与 US-149/7.4 的“批次摘要”不符。
- **P2-6 US-465 L4 与 Q8 冲突**：`US-465.yaml:127` `clearance: L4`，Q8 明确初期 L4 不跑 agent；
  应显式拒绝或加阶段开关，避免误执行。
- **P2-7 分发凭据校验只覆盖 distribution**：`DistributionGuard.validate_submission` 不校验 `adoption_distribution`
  （`distribution_service.py:45-75`），采纳时才失败。提交期校验。
- **P2-8 工作流进度不可见**：WorkflowRun/step_states 无 API 暴露；review detail 的 steps 来自任务状态审计，
  看不到 DAG 每步。增加步骤视图。

### P3（健壮性/一致性，可择机）

- **P3-1 manifest 双写路径脆弱**：引擎 `artifact_collect` 构造 `{task_id,classification,...}`，
  但 sink `write_manifest(handler)` 只收 handler（`clients/artifacts.py:73`），靠 `TypeError` 回退；
  一旦签名变化会静默写错 schema。建议统一 manifest 契约。
- **P3-2 风险/严重度语义不统一**：workflow 的 `severity`、review 的 `risk_level`、SAST 的 `critical/major`
  三套映射散落（`review_service.py:49-60`），建议单一枚举。
- **P3-3 指标字段重复**：`hours_saved/time_saved_hours`、`feedback_count/feedback_tasks` 并存（`schemas/metrics.py`），
  前端易误用。
- **P3-4 代码 review 无 MR 评论回写**：US-407 的 P1 增强未做，用户仍需在 IDE/GitLab 内二次操作，削弱省人时。

---

## 6. 价值排序

### 第一梯队（高价值 + 修复后可快速点亮）
1. **US-102 夜间静态检查 / US-137 ADR / US-450 测试报告 / US-452 外场脱敏 / US-441 BOM 合规**
   —— 文档/报告输出，采纳即自动 file_sync，闭环最短；修 P0-1/2 即可用。
2. **US-407 算法 MR review / 代码 Review 楔子（Q2）**
   —— 高频刚需、易度量；但依赖 P0-1/2/4/5 + P1-1，修好后是 adoption 数据的第一来源。

### 第二梯队（高价值，依赖批量/子检查点）
3. **US-101 / 106 / 111 / 401 / 402 / 404 / 415 / 425**
   —— 省人时最大，但必须先补父子/矩阵（P0-3）与子检查点（P1-3），并接真实执行（P1-4）。
4. **US-131 / 117 / 119 / 141 / 143**
   —— triage/审查类，规则化即可产生高价值；依赖 P0-1 与 UI 预览（P0-5）。

### 第三梯队（组织价值，依赖团队视角）
5. **US-149 / 150 / 151 / 154 / 155**
   —— 平台从个人工具变组织能力的关键；依赖 P1-6。

### 第四梯队（合规底线，当前最难跑通）
6. **US-459 / 460 / 464 / 465**
   —— 合规价值最高，但审批闭环（P1-2）、L4 策略（P2-6）、审计（P1-1）都未就绪，建议明确“阶段 0 仅报告不阻断”。

### 建议降级/收敛
- US-110、US-140、US-410、US-440、US-455、US-463、US-466：外部上下文强、主观、难度量，
  建议从 P0/P1 叙事中移出，或仅保留“报告草案”定位，不承诺自动化闭环。

---

## 7. 修复路线图（按依赖顺序）

1. **统一契约（P0-1）**：WorkflowDef `params_schema` → apiserver schema + handler 参数共用；
   增加提交/执行契约测试。这一步不做，其余都是空谈。
2. **工作流入口（P0-2）**：`/api/v1/workflows` + `workflow_id` 提交 + console 模板目录。
3. **交付物可审（P0-5）**：任务终态写 artifact 缓存（manifest/预览/diff/self_review），
   增加内容/签名下载端点。
4. **采纳分发（P0-4/P1-9）**：把 WorkflowDef distribution 落入 `adoption_distribution`，
   code 默认 MR、file 默认同步，提交期校验凭据。
5. **批量语义（P0-3）**：parent/batch + 矩阵展开 + 父任务聚合 + 失败重排。
6. **执行真实化（P1-4）**：从“最高价值且外部依赖最少”的 US-102/137/450 开始接真实执行；
   算法/固件按适配器分批接入，未接入前显式标注“合成”。
7. **治理闭环（P1-1/P1-2/P1-5）**：沙箱审计、审批 API、采纳率定义统一。
8. **团队与体验（P1-6/P2-*）**：团队视图、批次通知、DB 级分页。

---

## 8. 附录：关键证据索引

- 提交参数：`platform/services/apiserver/schemas/tasks.py:48-88,130-157`
- 运行时参数：`agent-runtime/tidal_runtime/handlers/{code_dev/params.py:27-44, code_eval/params.py:13-26,
  review/params.py:28-34, doc/params.py:19-27, data/params.py:21-31}`
- 运行入口校验：`agent-runtime/tidal_runtime/main.py:90-101,323-361`
- 工作流路由：`agent-runtime/tidal_runtime/workflow_registry.py:88-165`；
  `platform/services/runner/workflow_host.py:26-57`
- 引擎：`platform/services/runner/workflow_engine.py:388-577,629-716,719-764,793-825,889-917`
- 模型冻结：`platform/tidal/workflow.py:79-97,200-276,337-401`
- 审核/采纳：`platform/services/apiserver/services/review_service.py:99-212,476-565,627-704`
- 分发：`platform/services/apiserver/services/distribution_service.py:45-150`；
  `platform/services/distributor/service.py:60-120`
- 指标：`platform/services/apiserver/services/metrics_service.py:112-200,323-430`
- 装配：`platform/services/apiserver/app.py:259-289`；`platform/services/wiring/production.py:431-453`
- 工作流定义：`agent-runtime/workflows/rnd/US-401.yaml`、`US-407.yaml`、`US-415.yaml`、`US-425.yaml`、
  `US-460.yaml`、`US-465.yaml`、`agent-runtime/workflows/code_review.yaml`
- 领域 handler：`agent-runtime/domain_handlers/rnd/handlers/algorithm.py:25-90`、
  `software.py:31-75,940-1000`
- 审批：`agent-runtime/tidal_runtime/step_handlers/approval_gate.py:107-338`、
  `approval_store.py`；`platform/services/apiserver/routers/credentials.py:199-238`
- 产品决策：`plans/specs/14-product-decisions.md:16-19,27-32,66-73`
- 审核规范：`plans/specs/15-review-workbench.md:12-45`
- 工作流规范：`plans/specs/13-workflow-framework.md:50-68,99-114`
- 演示旁路：`scripts/demo_code_review.sh:120-230`（内存栈手工 `write_manifest`，未覆盖真实沙箱参数）