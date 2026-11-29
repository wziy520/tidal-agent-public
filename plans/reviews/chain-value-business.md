# 职能岗（US-2xx）与制造类（US-3xx）故事链完整性与价值审查

> 日期：2026-11-24 ｜ 范围：`plans/usecases/business-roles.md`（US-201..256，56 条）+
> `plans/usecases/mfg-type-manufacturing.md`（US-301..369，69 条）
> 基准：`plans/specs/13-workflow-framework.md`、`13a-mfg-workflows.md`、`14-product-decisions.md`
> 代码实证：`platform/services/{scheduler,runner,distributor,apiserver}/`、
> `agent-runtime/workflows/mfg/`、`agent-runtime/domain_handlers/mfg/`、`tidal/workflow.py`
> 方法：逐条比对「提交→排队→准入→执行→检查点→产物→分发→自主审核→采纳→反馈→度量」，
> 对 21 条代表性故事做端到端追踪，并对全部 125 条故事做定义/模板/handler/连接器覆盖统计。

## 0. 结论摘要

**核心判断：生命周期骨架已具备，但「提交契约 ↔ 执行契约」在三个层次（控制台兜底模板 / apiserver schema / runtime handler）
各自为政，导致 125 条故事通过公开 API 的可执行数为 0。** 已实现的自主审核工作台、采纳分发、反馈与度量链路，
因上游产不出成功任务而无法产生业务价值。

最关键的三个事实：

1. **69 条 大型科技制造企业 故事无一可从 API 提交。** `TaskEnvelopeFields` 无 `workflow_id` 字段，五类 params 模型
   `extra="forbid"`，实测 `workflow_id/project_space/data_level/zone` 均被拒；工作流专属参数（如
   `orders_uri/capacity_uri`）同样被拒。runner 侧只能按 `task_type` 猜测，大型科技制造企业 的 doc=14 / data=27 / review=26
   必然 `AmbiguousWorkflow` 并静默回退 legacy（`agent-runtime/tidal_runtime/workflow_host.py:146-168`）。
2. **56 条职能故事连「正确的参数形状」都没有。** 控制台兜底模板、apiserver 模板 schema、runtime handler
   三套字段互不相同（`source_files/doc_template` vs `input_uris/doc_kind/output_format` vs `sources/template`），
   实测 doc/data/review 三类全部 `params_invalid` → 退出码 1，产物与审核项都不会产生。
3. **涉密故事的价值安全不成立。** 服务端分级恒为 L2（用户无法上调），`workflow.clearance` 无消费者；
   审核与采纳都只认 owner，采纳时 doc/data 一律强制 `file_sync`，不看 L3/L4。财务/HR/法务/审计的
   「价值」在这些缺陷下反而是风险。

缺陷统计：**P0 8 项、P1 9 项、P2 6 项、P3 4 项**。21 条代表性故事中，14 条（全部 US-2xx）
断在提交或执行契约；7 条（大型科技制造企业 定义与处理器已具备）仅因 API 不可达，并受审批/分级/连接器二次阻断。

---

## 1. 核心循环现状（十个阶段）

| 阶段 | 现状 | 关键证据 |
|---|---|---|
| 提交 | 基础任务可创建；工作流/项目空间/密级不可表达 | `platform/services/apiserver/schemas/tasks.py:20-95`（`_Strict extra=forbid`；`DocParams/DataParams/ReviewParams` 无 workflow 字段） |
| 排队 | 可用（幂等、配额、软配额降级、outbox） | `services/apiserver/services/task_submit.py:88-220` |
| 准入 | 租户配额/组织配额/PDP 可用；但分级恒 L2 | `task_submit.py:141-187`；`services/apiserver/services/governance.py:54-70` |
| 调度 | 可用（ETA、drain、抢占、Kueue） | `services/scheduler/{admission,dispatch,events,eta}.py` |
| 执行 | **断**：五类任务的 API 参数与 runtime handler 不兼容 | `agent-runtime/tidal_runtime/main.py:99-105,337-361`；handler params 见 §7 P0-2 |
| 检查点 | 可用（legacy 与 workflow 两套都实现步骤级恢复） | `services/runner/workflow_engine.py:428-470`；`handlers/doc/handler.py:37-62` |
| 产物 | 可用（manifest、citation、DLP 可选） | `step_handlers/artifact_collect.py:45-84` |
| 分发 | 可用（file/git/webhook + ABAC 门）；但采纳路径绕过密级 | `services/distributor/service.py:83-118`；`review_service.py:476-504` |
| 自主审核 | 可用且为默认首页（产物卡片/风险排序/批量/采纳驳回） | `console/src/router.tsx:42-43`；`services/apiserver/services/review_service.py:99-262` |
| 采纳→反馈→度量 | 可用（采纳触发分发、反馈、adoption/value/showback） | `review_service.py:171-211`；`feedback_service.py:24-86`；`metrics_service.py:113-195` |

> 结论：断点集中在「提交与执行」，以及「分级与涉密审核」。下游工作台不是短板，反而是当前最完整的一段。

---

## 2. 覆盖与量化

| 维度 | US-2xx（职能） | US-3xx（大型科技制造企业） |
|---|---|---|
| 故事数 | 56（P0 10 / P1 26 / P2 20） | 69（P0 28 / P1 35 / P2 6） |
| WorkflowDef | **0** | 69（全部加载通过） |
| 领域 handler | 仅复用 5 个通用 handler | 58 个 ID 去重后的 大型科技制造企业 handler（覆盖 69 故事） |
| 故事级零代码模板 | 6 个（PRD/周报/工单/合同/报销/死链），覆盖 6/56 | 0（本应全部由 WorkflowDef 承载） |
| 周期/订阅类故事 | 14 条，订阅实现 **0** | 多条周度/日度类，同样无订阅 |
| 机密以上故事 | 约 20 条 L3（财务/HR/法务/审计），API 可设分级 **0** | L3 42 条、L4 11 条；任务级分级不可设 |
| 需只读 MCP 的 P1/P2 | 6 条显式 + 多数据源隐含 | 约 41 条 |
| 已实现连接器 | Git/CI/Wiki/对象存储/IM（9 个 P0 server）+ Harbor | 同左；PLM/MES/QMS/ERP/SCM/WMS/ALM/CLM 均无 |
| 公开 API 端到端可执行 | **0/56** | **0/69** |

说明：
- `agent-runtime/workflows/` 只有 `mfg/`、`rnd/`、`code_review.yaml`，不存在 US-201..256 定义。
- 种子模板见 `platform/services/apiserver/seed_templates.py:82-212`，其中故事级模板仅
  `prd-structure:142`、`weekly-report-merge:153`、`ticket-classify:164`、`contract-diff:175`、
  `expense-precheck:188`、`doc-link-audit:201`。

---

## 3. 代表性故事链追踪（21 条）

图例：✅ 可用；⚠️ 名义存在但语义不满足；❌ 断；— 不适用。

### 3.1 职能岗 P0（10 条中最关键的 6 条）

| 故事 | 提交/模板 | 执行定义/处理器 | 检查点/产物 | 审核→采纳→分发 | 结论 |
|---|---|---|---|---|---|
| **US-201** PRD 结构化 | ⚠️ `prd-structure` 接受 `input_uris/doc_kind/output_format` | ❌ DocHandler 要求 `sources[].uri/media_type` + `template∈{prd,api_docs,...}`，无 `report/manual`；实测 params_invalid | 产物结构接近六章，但无需求编号、无「冲突项引用原文」抽取、`sources.json` 无输入哈希/模板版本 | 无法到达 | 断在执行；即使跑通也只满足 6 条 AC 中的约 3 条 |
| **US-205** 设计稿走查 | ❌ 无模板 | ❌ 平台无图像/视觉处理；`extract_text` 仅 md/txt/pdf/docx/xlsx | — | — | **结构性不可行**：P0 故事选了一个当前模型/工具链不支持的能力 |
| **US-210** 文档死链周巡检 | ⚠️ `doc-link-audit` 传 `rules:[dead_link,anchor,term_consistency]` | ❌ ReviewHandler 的 `_analyse` 只实现 sql/sast/incident/contract，其余 target 返回空 findings；且无 HTML 链接解析/站内抓取 | 无 | 无 | 断在执行，且周度订阅不存在 |
| **US-213** 多项目周报汇总 | ⚠️ `weekly-report-merge` 传 `doc_kind=report` | ❌ DocHandler 模板枚举无 `report`；无五字段抽取/术语归一/新旧日期判定 | ❌ 只出 md/docx，不出 xlsx 对比表 | 无法到达 | 断在执行；订阅缺失 |
| **US-233** 工单归类+回复草稿 | ⚠️ `ticket-classify` 传 `transform=classify` | ❌ DataHandler 仅支持 `dedup/pii_mask/aggregate/sql_review`，`classify/extract/custom` 未实现；无知识库检索 | PII 掩码能力存在 | 无法到达 | 断在执行；改名不改变语义 |
| **US-245** 自然语言取数 | ❌ 无模板；API `DataParams` 只有 `input_uris/transform/read_only` | ⚠️ DataHandler 支持 `sql/dataset` 与只读守卫，但 API 不暴露 | 结果截断/只读守卫存在 | 无法到达 | 有内核、无入口；数据集连接器也缺失 |
| **US-246** 周期经营报表 | ❌ 无模板 | ⚠️ `aggregate` 存在，但无阈值异常标注、无维度贡献 Top3 | — | — | 断在提交/调度；订阅缺失 |
| **US-249** 高管经营简报 | ❌ 无模板 | ❌ 需财务/销售/客服/项目/HR 五源只读，连接器均无 | — | — | 断在数据源与订阅 |

**价值判断**：US-201/213/210/233/246/249 都是「每周/每月重复、单次 1–6 人时」的高价值场景；
当前不是「体验差」，而是「一条也跑不出来」。US-205 建议从 P0 降级，直到引入视觉模型与图像产物管线。

### 3.2 职能岗敏感数据（L3）代表

| 故事 | 提交/模板 | 执行 | 分级/审批 | 采纳/分发 | 结论 |
|---|---|---|---|---|---|
| **US-217** 月度管理报表勾稽 | ❌ 无模板/定义 | ❌ DataHandler 仅 CSV/JSONL；无 xlsx 多 sheet、无科目-部门-期间三维勾稽 | ❌ 无法声明 L3；`workflow.clearance` 无消费者；无提交审批 | ❌ 采纳对 data 强制 `file_sync` | 价值与安全同时不成立 |
| **US-221** 简历初筛 | ❌ US-2xx 无定义 | ⚠️ 大型科技制造企业 `US-357` + `resume_screen` 存在，但 API 不可达 | ❌ `US-357` 为 L3 却无审批门；采纳 data/doc 自动同步 | ❌ 候选人数据可被同步到个人空间 | 复用 大型科技制造企业 能力即可，但必须先修分级/采纳 |
| **US-222** 薪酬带宽测算 | ❌ 无定义 | ⚠️ 大型科技制造企业 `US-358` + `comp_band_analysis` 存在 | ❌ L3 无审批；工号化只在 handler 内 | ❌ 同 US-221 | 同上 |
| **US-225** 合同偏离清单 | ⚠️ `contract-diff` | ❌ ReviewParams 形状不符；`contract_findings` 只有「breaking」一条启发式，不是六类风险条款 | ❌ L3 不可设 | ❌ 产物可能被自动同步 | 模板名实不符，价值≈0 |
| **US-250** 董事会材料 | ❌ 无模板 | ❌ 多源拉取 + pptx 生成均无 | ❌ 双人授权/水印无实现 | ❌ | 断在提交与产物 |
| **US-253** 审计抽样/凭证匹配 | ❌ 无定义 | ⚠️ 大型科技制造企业 `audit_sampling` 存在 | ❌ 独立租户/双人复核无任务级落地 | ❌ | 同上 |

### 3.3 制造类（大型科技制造企业）代表

| 故事 | 定义/处理器 | 执行前置 | 分级/审批 | 结论 |
|---|---|---|---|---|
| **US-333** 多工厂多情景排产 | ✅ `US-333.yaml` + `production_planning`（确定性扣维护窗、风险区间、不写排产） | ❌ API 无法提交 `workflow_id/project_space/orders_uri...`；MCP `erp/mes/scm` 不在已实现连接器 | L2；无审批 | **能力已具备、入口缺失**；修 P0-1 后 P0 快照路径可跑 |
| **US-337** PPAP 完整性核对 | ✅ `US-337.yaml` + `ppap_check`；AC 对齐（缺证不因参数相近放行） | ❌ API 不可达 | ⚠️ L3 + `two_party` 审批门，但 approvers 是字符串 `role:domain-owner`，无法匹配真实用户；无审批 API | 断在提交；跑通也会卡死在审批 |
| **US-344** 全链路追溯核对 | ✅ `US-344.yaml` + `traceability_chain_check` | ❌ API 不可达；`mes/wms/datalake` 连接器缺失 | L3，无审批门 | 同上 |
| **US-353** 车型 BOM 成本拆解 | ✅ `US-353.yaml` + `cost_analysis` | ❌ API 不可达；`erp/plm/mes` 连接器缺失 | L3 + 审批门（角色未解析）；采纳强制 `file_sync` | 价值高但安全链断裂 |
| **US-357** 简历批量初筛 | ✅ `US-357.yaml` + `resume_screen`（脱敏、只给排序建议） | ❌ API 不可达 | **L3 且无审批门**；采纳强制 `file_sync` | 首个「能跑也不要跑」的反例 |
| **US-359** 合同条款比对 | ✅ `US-359.yaml` + `contract_deviation_review` | ❌ API 不可达；`contract/legal` 连接器缺失 | L3 + 审批门（角色未解析） | 同上 |
| **US-369** 标准/术语一致性 | ✅ `US-369.yaml` + `standard_terminology_check` | ❌ API 不可达；`knowledgebase/standard` 与已实现的 `wiki` 命名不一致 | L1 + file_sync | 修入口后价值可兑现 |

**正面结论**：13a 的 69 个定义结构完整（params_schema / context_refs / DAG / distribution / clearance / checkpoint），
大型科技制造企业 handler 不是空桩（如 `production_planning` 真做产能-维护窗-物料缺口计算），多数故事 AC 能在 handler 中找到对应逻辑。
**断点在「怎么把一个 WorkflowDef 提交进来」以及「跨系统只读怎么取数」**。

---

## 4. 完整性评估

### 4.1 US-2xx：链条「从第一环就断」

- **提交**：模板 schema 允许 `input_uris/doc_kind/output_format`，但控制台向导还会附加
  `distribution/context_refs/mcp_tools`（`console/src/components/form/TaskWizard.tsx:146-176`），
  而种子模板 schema 均为 `additionalProperties:false`（`seed_templates.py:9-21` 等），导致「配置分发/MCP」这一步
  在模板路径必然 400。
- **执行**：apiserver 参数 → runtime 参数无适配层。实测三组：
  ```text
  DocParams    平台 {input_uris, doc_kind, output_format}   → runtime 需 {template, sources[]}
  DataParams   平台 {input_uris, transform}                 → runtime 需 {operations[], input_uri}
  ReviewParams 平台 {source_uri, rules}                     → runtime 需 {target, inputs[]}
  ```
  入口：`platform/services/apiserver/schemas/tasks.py:72-95`；契约：`agent-runtime/tidal_runtime/handlers/{doc,data,review}/params.py`；
  校验失败映射：`agent-runtime/tidal_runtime/main.py:99-105`（`params_invalid` → `EXIT_FATAL`）。
- **检查点/产物**：能力存在，但永远到不了。
- **审核/采纳/反馈/度量**：能力存在，且是全仓最完整的一段（见 §1），但因无 SUCCEEDED 产物而空转。
- **周期任务**：14 条故事要求订阅（周报/月结/巡检/简报/质量巡检/资产盘点/合同到期），全仓无 subscription
  对象、cron 字段或补偿策略（`grep subscription|cron` 仅命中备份 CronJob 与通知订阅）。

### 4.2 US-3xx：定义完整、入口缺失、集成不足

- **提交**：无 `workflow_id` 通道，无 `/api/v1/workflows` 目录/参数校验（spec 13 §7 要求），
  apiserver 从未调用 `WorkflowRegistry.validate_submission`。
- **执行**：runner 与 sandbox 已接入注册表（`runner/main.py:117-120`、`tidal_runtime/main.py:327-361`），
  属于「只差一个可提交的 workflow_id」。
- **连接器**：P0 故事设计为「域内快照」可跑通（这是正确的降级设计）；P1 35 条依赖
  `plm/mes/qms/erp/scm/wms/datalake/alm/testmgmt/clm/legal` 只读，实际连接器目录只有 9 个 P0 server + Harbor（`services/mcpgateway/connectors/catalog.py:38-48`），且工作流里的 server 名与 `mcp_catalog.py` 的 D0x
  命名不一致。用户选择的 `mcp_tools` 也没有注入 Job 的 `allowed_mcp_tools`
  （`platform/services/runner/renders/job.py:84` 用的是平台配置）。
- **审批**：16 个定义含 `approval_gate`，但 approvers 写作 `- role:domain-owner`（YAML 解析为字符串），
  handler 只做 `str(uid)`，没有角色→人员解析（`step_handlers/approval_gate.py:187-194`）；
  平台也没有任务审批 API（仅凭据租约有审批）。默认 `InMemoryApprovalStore`，沙箱重启即丢失。
- **分级**：`Task` 模型无 `clearance` 字段，Job spec 取 `task.clearance` 恒空（`renders/job.py:72`），
  产物 manifest 的 `classification` 只会退回 `data_level`（恒 L2）。

### 4.3 断链清单（按故事类别）

| 类别 | 断链位置 | 影响故事 |
|---|---|---|
| 文档/内容 | 模板参数→DocHandler；xlsx 结构化；图片 | US-201/205/209/212/213/229/230/231 |
| 表格/数据 | 模板参数→DataHandler；xlsx/join；classify | US-217/218/219/233/237/242/246/247/253/254 |
| 合同/审查 | 模板参数→ReviewHandler；规则集 | US-225/226/227/243/250 |
| 取数/连接 | API 不暴露 sql/dataset；连接器 | US-245/246/249/252；US-3xx P1 |
| 周期 | 无 subscription | US-210/214/231/244/246/247/249/252 等 14 条 |
| 分级/审批 | data_level 不可设；审批不可签 | US-217/221/222/225/250/253/254；US-3xx L3 42 条 |

---

## 5. 合理性评估（角色习惯与门槛）

1. **模板化/零代码**：方向正确，但种子模板 `zero_code` 默认 False（`template_support.py:133`），
   且缺 `roles/artifacts/example_params`；控制台仍显示「高级参数」兜底表单。对 PM/财务/HR 这类
   「不填 YAML」的用户，当前体验是「先选一个技术模板，再看到一堆对不上的字段」。
2. **文档处理习惯**：职能岗产物以 docx/xlsx/pptx 为主（business-roles §4.5）。DocHandler 能出 docx，
   但渲染器只支持标题/段落（`doc/extract.py:61-110`），无表格、无样式；数据侧不能读写 xlsx。
   这会让用户回到本地 Office 二次加工，平台价值被截断。
3. **数据源连接**：财务/HR/法务/销售/内审故事的核心是「从业务系统只读取上下文」，而 D01–D07
   只在目录里有条目，没有 connector 实现；`mcp_tools` 选择也不会生效。对非技术用户，
   「上传导出包」是可行降级，但故事文本大量写「通过 MCP 只读拉取」，验收标准无法满足。
4. **制造集成**：PLM/MES/QMS 是制造角色的「水电」；13a 已正确把 P0 设计为快照、P1 才依赖连接器，
   但 P1 占 35/69，连接器 0 实现意味着制造价值只能在 P0 的 28 条里兑现。P0 中的 L3（如 US-337/344/353/357）
   又受分级/审批缺陷影响，实际可兑现面更窄。
5. **潮汐与三班制**：制造窗口 `mfg-lowpeak` 是领域正确设计；但 `WorkflowDef.window` 未被调度器消费，
   窗口由租户级配置决定，无法表达「同一租户内研发 18:00 / 制造 22:00」的分域窗口。
6. **敏感数据分级**：「分级而不是一刀切」是正确原则，但实现成了「一律 L2」，既没有保护机密，
   也没有给公开内容更宽松的体验。用户无法在提交时声明密级，模板 `sensitivity` 也没进入
   `PolicyData.template_levels`（默认空），机密模板与普通模板在治理上无差别。
7. **审批与双人复核**：故事反复要求「机密任务三方/双人」「产物下载二次授权/水印」。当前审核只有
   owner 一人、无评审人角色、无下载二次认证/水印，审批门又不可签。对法务/HR/财务，这不是体验问题，
   是合规红线。
8. **价值度量口径**：`metrics_service.value` 把「本周期所有 SUCCEEDED」都按 task_type 系数计入节省人时，
   包括被驳回或从未审核的任务（`metrics_service.py:151-170,359-371`）。北极星「采纳率 + 节省人时」
   中的人时会被成功率而非采纳率驱动，容易虚高。

---

## 6. 价值评估与排序

排序依据：单次节省人时 × 频次 × 可兑现度（修复成本） × 风险。

| 优先级 | 故事群 | 价值 | 当前可兑现 | 主要阻塞 |
|---|---|---|---|---|
| **V1** | US-3xx P0 快照类（28 条：排产/PPAP/SPC/OEE/追溯/EHS/BOM 成本/专利…） | 单次 0.5–4h，日/周/月频；制造角色刚需 | **0%** | P0-1（提交入口）；L3 需 P0-5/6/7 |
| **V2** | US-2xx P0 周期类（US-210/213/233/246/249） | 单次 1–6h，周/月频；覆盖 PMO/客服/分析/高管 | **0%** | P0-2/3/4 + P1-1（订阅）+ P1-4/5/6 |
| **V3** | US-2xx 敏感分析类（US-217/218/221/222/225/250/253/254） | 单次 2–8h，月/季频；财务/HR/法务/内审 | **0%** | P0-5/6/7（安全）+ P0-2 + 连接器 |
| **V4** | US-3xx P1（35 条，PLM/MES/QMS/ERP 只读闭环） | 高，但每条都依赖跨系统连接 | **0%** | P1-3（连接器）+ P0-1 |
| **V5** | US-2xx 内容/设计类（US-205/229/230） | 中；品牌/合规规则需行业词典 | 0% | 缺视觉（US-205）、缺渠道模板与合规词库（US-229/230） |
| **V6** | US-2xx P2（20 条）+ US-3xx P2（6 条） | 中低；多为写回/跨域/特殊运行时 | 0% | 按季度排期 |

**建议的价值叙事顺序**（与 14 Q2/Q16 一致）：

1. 先修 **提交→执行契约**，让 US-3xx P0 的 28 条与 US-2xx 的 5–6 条周报/工单/巡检故事真正跑通；
   这批故事有明确的人时与频次，且不依赖新连接器。
2. 再修 **分级/审核/采纳**，把财务/HR/法务的 L3 故事转为「可承诺合规」的价值，而不是风险。
3. 最后扩 **连接器与订阅**，P1 制造与周期经营报表才具备规模化价值。

---

## 7. 断链缺陷清单

### P0 — 阻断/安全（8 项）

**P0-1 公开 API 无法声明工作流/项目空间/域，69 个 大型科技制造企业 定义全部不可达**
- 位置：`platform/services/apiserver/schemas/tasks.py:20-95`（`_Strict`、无 `workflow_id`）；
  `agent-runtime/tidal_runtime/workflow_host.py:146-168`；`agent-runtime/tidal_runtime/workflow_registry.py:94-117`。
- 触发：任意 `POST /tasks` 带 `workflow_id/project_space/domain_cell` → 422 `extra_forbidden`（已实测）。
  不带则按 task_type 路由，大型科技制造企业 doc/data/review 为 14/27/26 个，必触发 `AmbiguousWorkflow` → 回退 legacy。
- 影响：spec 13 §7 的 `/api/v1/workflows`、提交时 params_schema 校验、135 定义执行全部落空；
  US-3xx 的价值为 0。
- 修复：任务信封增加受控字段 `workflow_id`（或模板绑定 workflow_id）；apiserver 在提交时调用
  `WorkflowRegistry.validate_submission` 与服务端分级注入；增加 `/workflows` 目录（只读，含 params_schema 与 clearance）；
  补一条「HTTP 提交 US-333 → 真实 workflow 执行」的 e2e。

**P0-2 API/模板参数与 runtime handler 契约不一致，五类任务执行即 FATAL**
- 位置：`platform/services/apiserver/schemas/tasks.py:48-95` 对
  `agent-runtime/tidal_runtime/handlers/{doc,data,review,code_dev,code_eval}/params.py`。
- 实测：doc/data/review 平台形状在 runtime 模型全部校验失败（`template/sources`、`operations/input_uri`、`target/inputs` 缺失）；
  code_dev/code_eval 同样不一致（`repo_url/instruction` vs `mode/repo/targets`；`repo_url/eval_suite_uri/command` vs `suite/snapshot_uri`）。
- 影响：`agent-runtime/tidal_runtime/main.py:99-105` 返回 `EXIT_FATAL`，任务 FAILED，无产物、无审核项。
- 修复：定义**唯一**的任务 params 契约（建议以 runtime HandlerParams 为准，apiserver 复用/镜像），
  或增加显式适配层 `platform → runtime`；补「模板提交 → handler.validate_params 成功」的契约测试；
  控制台 TS 类型同步生成，禁止三处手写。

**P0-3 种子模板 schema 拒绝向导的分发/MCP 字段，零代码「交付与取数」不可配置**
- 位置：`seed_templates.py:9-21,30-37,43-53`（`additionalProperties:false`）；`console/src/components/form/TaskWizard.tsx:146-176`
  （无条件注入 `distribution/context_refs/mcp_tools`）。
- 影响：用户选择「文件同步 / MR / 只读工具」后提交 400；模板路径下 Q14 的「采纳后分发」只能靠兜底策略，
  P1 故事的 MCP 取数无法配置。
- 修复：模板 schema 显式声明 `distribution/context_refs/mcp_tools/adoption_distribution`（或统一由信封承载、
  不进入 params schema 校验）；向导按模板能力显示步骤。

**P0-4 56 条职能故事没有 WorkflowDef，P0 故事能力缺口被模板名掩盖**
- 位置：`agent-runtime/workflows/` 无 US-2xx 文件；6 个故事级模板见 `seed_templates.py:142-212`。
- 具体缺口：US-205 无图像/视觉能力（`doc/extract.py:14-25`）；US-245 SQL 入口不存在（`schemas/tasks.py:90-94`）；
  US-233 `classify` 未实现（`handlers/data/handler.py:102-104,159-164`）；US-210 死链规则为空
  （`handlers/review/handler.py:113-123`）；US-213 无 `report` 模板与五字段抽取。
- 影响：10 个 P0 职能故事 0 可执行；宣称为「零代码模板」的能力名实不符。
- 修复：为 US-2xx 建 WorkflowDef（可复用 大型科技制造企业 的 resume/comp/contract/cost handler），优先
  US-201/210/213/233/246/249；US-205 补视觉模型或降级为 P2；模板必须绑定 workflow_id 与产物契约。

**P0-5 分级/密级不贯通：data_level 恒 L2，clearance 无消费者**
- 位置：`services/apiserver/services/governance.py:54-70`（默认 L2，模板 levels 默认空）；
  `task_submit.py:181-187`（读取 `params.data_level`，但 schema `extra=forbid` 使该键不可提交）；
  `renders/job.py:62-74`（`task.clearance` 在 Task 模型上不存在）；`platform/tidal/models.py:94-131`（无 clearance）。
- 影响：42 个 L3 + 11 个 L4 工作流在 PEP/egress/artifact/风险排序中全按 L2；
  财务/HR/法务/审计的「机密隔离」价值不成立。
- 修复：提交时以 `WorkflowDef.clearance`/模板 `sensitivity` 服务端写入 `Task.clearance/data_level/zone`，
  用户只能上调；Task 模型与 Job spec 贯通；PEP-2/egress/artifact/review 全读该字段；补负向测试。

**P0-6 采纳路径强制 file_sync，绕过 L3/L4「禁导出」**
- 位置：`services/apiserver/services/review_service.py:476-504`（doc/data 无目标时强制
  `file_sync adopted/{task.id}`，未判断 clearance）；分发 ABAC 又因 P0-5 只看到 L2
  （`services/distributor/service.py:83-105,136-141`）。
- 影响：US-357（L3 简历）、US-353（L3 BOM 成本）、US-344（L3 追溯）等一旦跑通并采纳，
  产物会被同步到个人空间，违反 13a 定义中 L3 默认 console-only、L4 禁导出的约定（如 US-337/US-353 的
  `distribution: console`）。
- 修复：采纳分发以 `task.clearance` 为准；L3 仅受控预览/双人授权下载，L4 禁止 file_sync/git_push；
  在 `_normalised_adoption_task` 增加 clearance 分支与拒绝审计。

**P0-7 审核只有 owner、无评审人/双人复核，L3 故事无提交审批**
- 位置：`review_service.py:99-120,559-565`（queue/detail/adopt/reject 全部 `owner_uid==principal.uid`）；
  `agent-runtime/workflows/mfg/` 中 L3 42 条仅 4 条含审批门（US-337/351/353/359），38 条无门；
  平台无「提交审批」对象。
- 影响：US-205「本人与评审人可见」、US-217/US-222「双人授权」、US-250「战略办授权」均不可实现；
  机密故事的价值伴随越权风险。
- 修复：引入 reviewer/approver 角色与任务级 ACL；L3 提交需数据 Owner 二签、L4 双人四眼；
  审核工作台支持「指派评审人 / 双人通过」；审批记录进审计链。

**P0-8 审批门不可运营：角色不解析、无审批 API、默认内存存储**
- 位置：`step_handlers/approval_gate.py:187-194`（approvers 直接 `str(uid)`）；
  定义如 `US-337.yaml:151-154` 写作 `- role:domain-owner`；`step_handlers/__init__.py:106-121`
  （仅当设置 `TIDAL_APPROVAL_STORE_PATH` 才用 FileApprovalStore，否则 InMemory）；
  16 个工作流的 gate 无对应批准端点（仅 `routers/credentials.py` 的凭据审批）。
- 影响：US-337/353/359/330/331 等在执行到审批步后无人可签，任务反复挂起/过期；
  重启后已批准状态丢失。
- 修复：定义角色→人员解析（组织目录）；apiserver 增 `POST /tasks/{id}/approvals/{approval_id}`；
  生产强制 File/DB ApprovalStore；审批 token 在 file_sync/git_push/artifact 下载前校验。

### P1 — 功能/价值（9 项）

**P1-1 无订阅/周期任务**
- 位置：全仓无 subscription/cron 对象（`services/apiserver/routers/tasks.py`、`schemas/tasks.py` 均无）。
- 影响：14 条周期故事（US-210/214/231/244/246/247/249/252 等）只能手工重复提交，失去「配置一次自动跑」的核心价值。
- 修复：轻量 Subscription 对象（cron、补偿策略、失败告警、上期基线），复用任务状态机与检查点；控制台「订阅」入口。

**P1-2 无评审人/团队审核**
- 与 P0-7 同源；即使只做团队内互审，也需 `reviewer` ACL 与队列过滤。建议与 P0-7 一并实现。

**P1-3 制造/职能业务系统连接器缺失，P1 故事断在 fetch_context 首步**
- 位置：`services/mcpgateway/connectors/catalog.py:38-48`（仅 9 类）；工作流引用 `plm/mes/qms/erp/scm/wms/datalake/alm/testmgmt/clm/legal`
  均无实现；`mcp_catalog.py:328-360` 的 D0x 命名（hr/erp/clm）与工作流命名不一致；
  `renders/job.py:84` 未注入用户 `mcp_tools`。
- 影响：35 条 大型科技制造企业 P1 + 多条 US-2xx P1 无法形成「读上下文→出报告」闭环。
- 修复：先做 PLM/MES/QMS/ERP 四个只读 connector 的最小工具集（get_bom/list_orders/query_trace/get_ppap/get_report），
  统一 server 命名；把任务选择的工具并入 `allowed_mcp_tools`。

**P1-4 data handler 仅 CSV/JSONL，不支持 xlsx 与多表勾稽**
- 位置：`handlers/data/handler.py:82-88`；`handlers/data/ops.py:97-107`。
- 影响：US-217/218/219/242/246/253 等以 xlsx 为主的故事无法执行；财务三维勾稽、资产盘点匹配无实现。
- 修复：xlsx 解析（openpyxl/只读）与多输入 join；为财务/资产/审计提供领域 handler 或表格算子。

**P1-5 `classify/extract/custom` transform 未实现**
- 位置：`seed_templates.py:164-171`（ticket-classify 传 classify）；`handlers/data/params.py:21-24`
  与 `handler.py:102-104,159-164` 只实现 dedup/pii_mask/aggregate/sql_review。
- 影响：US-233 工单归类、US-246 经营报表的「分类/抽取」名存实亡。
- 修复：实现 LLM 分类算子（带置信度与「待人工分类」），或在模板中删去未实现的枚举。

**P1-6 ReviewHandler 的 docs/permission 目标恒 0 findings**
- 位置：`handlers/review/handler.py:109-123`；`rules.py` 仅 sql/sast/incident/contract 四类。
- 影响：US-210 死链巡检、US-243 报销预审输出空清单，用户会误以为「没问题」。
- 修复：实现 docs 规则（链接/锚点/术语）与费用规则；或明确返回「未实现，禁止使用」而不是空结果。

**P1-7 代码/文档评审的采纳不产生 MR 或目标分发**
- 位置：`review_service.py:484-504`（无目标则 doc/data 才兜底 file_sync；review 类型无兜底）；
  `seed_templates.py:30-37`（review 模板不含 `distribution`）；控制台无 `adoption_distribution` 编辑入口。
- 影响：14 Q2 的代码 Review 楔子即使跑通，采纳后也不会建 MR；Q14 的文件交付只能落到内部默认路径。
- 修复：评审模板/向导暴露 `adoption_distribution`；adopt 时对 `review` 类型按 task task_type 选择 MR/file 默认；
  无目标时明确提示并拒绝「静默无分发」。

**P1-8 DocHandler 产物缺模板版本/输入哈希/编号/冲突抽取**
- 位置：`handlers/doc/handler.py:206-214`（sources.json 只有 name/uri/chars/classification）；
  `handler.py:18-25`（六章名称与 US-201 不完全一致）；`_write_section:95-121` 无编号/冲突检测。
- 影响：US-201 的四条 AC 中「唯一编号」「冲突项引用原文」「模板版本与输入哈希」不满足。
- 修复：产物元数据写入模板版本 + 文件 sha256；增加需求编号与冲突抽取（可用确定性规则 + LLM 复核）。

**P1-9 价值度量把未采纳任务计入节省人时**
- 位置：`services/apiserver/services/metrics_service.py:151-170,353-377`（`succeeded` 全量计入系数人时）。
- 影响：北极星「节省人时」被成功率放大；用户提交后驳回也能「创造价值」。
- 修复：价值只计 adopted/adopted_edited 的人时（反馈人时同理），另列「候选节省」；showback 同步口径。

### P2 — 一致性与体验（6 项）

- **P2-1 无 `review.ready` 通知**：`notification_service.py:27` 只映射 `task.succeeded`；
  用户不知道「早上有待审产物」。修复：任务成功且有产物时发 `review.ready`（IM+站内）。
- **P2-2 零代码标签/示例缺失**：`template_support.py:133` 默认 `zero_code=False`，种子无 roles/artifacts/example；
  非技术用户看到的是「高级参数」。修复：模板元数据补全，按角色过滤。
- **P2-3 风险等级恒 medium**：`review_service.py:645-664` 由 data_level 派生；P0-5 未修前所有卡片同权。
  修复：接入任务声明/工作流 severity/产物风险。
- **P2-4 US-2xx 与 US-3xx 重复故事口径分叉**：US-221/357、US-222/358、US-225/359 内容重叠，
  只有 3xx 有定义与 handler。修复：明确「行业模板复用」映射，避免两套验收标准。
- **P2-5 反馈不反哺 agent**：`feedback_service.py` 只存储；无 prompt/规则回流通道。
  修复：按 task_type/workflow 聚合反馈，形成改进队列。
- **P2-6 任务级隔离缺失**：租户层 shared/dedicated 在建租户时固定，任务密级不会选 Namespace/RuntimeClass。
  修复：L3 任务强制 dedicated 租户或专用节点池（与 P0-5 联动）。

### P3 — 低风险（4 项）

- **P3-1** docx 渲染仅有标题/段落，无表格与样式（`handlers/doc/extract.py:61-110`），不满足财务/PMO 的表格交付。
- **P3-2** 反馈可在未采纳任务上提交（`feedback_service.py:82-86`），口径可被稀释。
- **P3-3** showback 按 `task.created_at` 归期（`metrics_service.py:206-210`），跨月长任务归属失真。
- **P3-4** 审批 token 生成后未被分发/导出消费者校验（`approval_gate.py` 产出 token，无消费点）。

---

## 8. 最小修复路线（按价值）

**Step 1（1–2 周，解锁 V1+V2 的一半）**
1. 统一任务 params 契约：以 runtime `HandlerParams` 为唯一真源，apiserver 适配/校验同一模型（P0-2）。
2. 任务信封/workflow 绑定：`workflow_id` 或模板→workflow 映射；提交时 `validate_submission`（P0-1）。
3. 模板 schema 接受 `distribution/context_refs/mcp_tools/adoption_distribution`（P0-3）。
4. 增加 e2e：HTTP 提交 US-333（快照）与 prd-structure，断言 SUCCEEDED + 产物 + 审核卡片。

**Step 2（1–2 周，解锁涉密价值）**
5. 服务端写入 `Task.clearance/data_level`，贯通 Job/PEP/artifact/review（P0-5）。
6. 采纳分发按密级分支，L3 禁自动同步、L4 禁导出（P0-6）。
7. 评审人 ACL + L3 双签（P0-7）。
8. 审批角色解析 + 审批 API + 持久化 store（P0-8）。

**Step 3（2–4 周，解锁周期与制造 P1）**
9. Subscription 对象（P1-1）。
10. PLM/MES/QMS/ERP 只读 connector 最小集（P1-3）。
11. xlsx/join 与 classify 算子（P1-4/5）。
12. 修正 docs/permission 规则与死链巡检（P1-6）。

**Step 4（体验/度量）**
13. 模板元数据与角色过滤、review.ready 通知、风险排序、价值口径（P2/P3）。

---

## 9. 已实现且不应被误伤的能力

- **自主审核工作台**：默认首页、产物卡片、批量、风险排序、采纳/驳回/修改后采纳、驳回重跑；
  `console/src/router.tsx:42-43`、`review_service.py:99-476`。
- **采纳→分发**：MR-only 强制、file_sync、webhook、ABAC 门、失败审计；`review_service.py:506-534`、
  `distributor/service.py:83-118`。
- **反馈与度量**：人时自评/质量/有用性/建议、adoption/value/showback；`feedback_service.py`、
  `metrics_service.py`。
- **执行内核**：DAG 引擎、步骤级检查点、drain/exit75、重试、审批挂起协议；`runner/workflow_engine.py`。
- **大型科技制造企业 69 定义与 58 个领域 handler**：加载校验通过，handler 具备确定性计算 + LLM 叙述，
  并非空桩；`agent-runtime/workflows/mfg/*.yaml`、`domain_handlers/mfg/handlers/*.py`。
- **隔离/准入骨架**：gVisor 信任判定已能读取 WorkflowDef（`runner/sandbox.py:22-25,146-148`），
  命名空间池、配额、PDP、DLP 均存在。

因此本审查的结论不是「推倒重来」，而是「把已经造好的能力接到正确的入口与分级上」。