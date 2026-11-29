# 大型科技制造企业 · 69 条 User Story 工作流定义（WorkflowDef）

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：工作流基线（供 agent-runtime / scheduler / distributor 共享实现）
> 来源：`plans/usecases/mfg-type-manufacturing.md` US-301..US-369（69 条）；契约：`01a-domain-contract.md` §11/§13；
> 架构：`00-architecture-brief.md`；调度：`12-scheduling-policy-control.md`；连接器：`08-mcp-connector-catalog.md`。
>
> **设计原则**
> 1. 每故事一条 `WorkflowDef`，字段固定为 `params_schema / context_refs / steps / distribution / notification / clearance / checkpoint`。
> 2. `steps` 是 DAG；节点 `uses` 只能取「共性步骤库」（12 个）或「领域专属 handler」（§3，55 个）。
> 3. 所有 P0/P1/P2 故事**默认不写回** PLM/MES/QMS/ERP；写回仅作为独立 P2 草稿能力（`approval_gate` 之后）。
> 4. 数据分级 → clearance：公开/内部=L1，秘密=L2，机密=L3，绝密=L4。L4 任务禁止 `file_sync`/`git_push` 导出，仅受控终端预览。
> 5. 窗口：`rnd-default`=18:00–08:00+周末；`mfg-lowpeak`=22:00–06:00 维护窗；`corp-window`=18:00–07:00，月末 3 天保护；`semi-window`=18:00–08:00 隔离；`oversea-local`=当地窗口。

## 0. 公共参数信封与约定

```yaml
CommonEnvelope:                    # 每个故事 params_schema 通过 extends 继承
  project_space: str               # 必填；org×project×label 三元组，任务强绑定
  domain_cell: enum                # rnd|mfg|corp|semi|oversea（与 WorkflowDef.domain_cell 一致，提交时校验）
  data_labels: list[enum]          # public|internal|secret|confidential|top_secret；缺省 fail-closed 按 confidential
  snapshot_uris: list[uri]         # P0 域内快照/导出包；禁止公网 URL
  deadline: datetime|null
  priority: int                    # 0..100
  approval_refs: list[str]         # 三方/双人四眼审批凭证 ID（L3=至少两方、L4=双人四眼）
  cost_center: str|null
```

**步骤引用约定**：`uses: <step|handler>`；`fan_out` 表示按集合并行子任务并在步骤边界检查点；`checkpoint` 取 `false|per_branch|per_module|...`（步骤级）。
**重试约定**：`retry: {max: 2, backoff: exp}`；可重试失败 = 退出码 2，抢占 = 退出码 75（复用 exit75，不耗重试预算）。
**审批约定**：`approval_gate` 的 `policy` 取 `none|two_party|dual_control|four_eyes`，对应 01a §13 与用法§5.1。

---

# 一、69 条故事逐条 WorkflowDef

## 4.1 嵌入式与车载软件（US-301..US-304）

### US-301 ｜ 嵌入式软件工程师 ｜ 夜间多分支 MISRA 检查与补测 ｜ code_eval ｜ P0

```yaml
id: US-301
title: 夜间多分支 MISRA 检查与补测
task_type: code_eval
domain_cell: rnd
priority: P0
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  branches: {type: list[str], len: "2..8"}
  rule_sets: {type: list[enum], values: [misra_c2012, cert_c, corp_coding]}
  severity_floor: {type: enum, values: [blocker, critical, major, minor]}
  patch_format: {type: enum, values: [unified, git]}
  toolchain_image: {type: str, note: 离线签名镜像 digest，禁止公网拉取}
context_refs:
  - snapshot:s3://${project_space}/input/branches.tar.zst
  - mcp:gitlab#list_repos            # A01 只读，P1 增强
  - mcp:ci#get_build                 # A05 只读，P1 增强
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [workdir], checkpoint: false}
  - {id: s2, uses: misra_check_patch, fan_out: branches, depends_on: [s1], inputs: {workdir: "s1.workdir", rules: "${rule_sets}", image: "${toolchain_image}"}, outputs: [report.json, coverage.json, fix.patch], retry: {max: 2, backoff: exp}, checkpoint: per_branch}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {summary_only: true, prompt: "按 Blocker/Critical/Major 汇总阻断项"}, outputs: [blockers.md], checkpoint: false}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [report.json, coverage.json, fix.patch, blockers.md], outputs: [artifact_manifest], checkpoint: false}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: [], checkpoint: false}
distribution:
  - {kind: console, note: 产物落项目空间加密目录，控制台预览}
  - {kind: file_sync, enabled: false, note: L3 默认禁下载，例外需数据 Owner 审批}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_branch)"
```

### US-302 ｜ 嵌入式软件工程师 ｜ 需求-代码-测试追溯矩阵核对 ｜ review ｜ P1

```yaml
id: US-302
title: 需求-代码-测试追溯矩阵核对
task_type: review
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  requirement_baseline_id: {type: str}
  repo_refs: {type: list[repo], len: "1..20"}
  test_report_refs: {type: list[str]}
  matrix_format: {type: enum, values: [xlsx, csv]}
  unassigned_policy: {type: enum, values: [flag, ignore], default: flag}
context_refs:
  - mcp:alm#get_requirement        # 需求基线，只读
  - mcp:gitlab#get_diff            # 提交记录，只读
  - mcp:testmgmt#get_report        # 测试报告，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, read_only: true}, outputs: [requirements, commits, tests]}
  - {id: s2, uses: traceability_matrix, depends_on: [s1], inputs: {standard: aspice, req: "s1.requirements", code: "s1.commits", test: "s1.tests"}, outputs: [trace-matrix.xlsx, gaps.md], checkpoint: false}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [gaps.md], prompt: "仅据矩阵生成孤立需求/无法归属说明，不臆造关联"}, outputs: [gaps-narrative.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [trace-matrix.xlsx, gaps.md, gaps-narrative.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-302/", note: 带工号水印}
notification: {events: [task.succeeded, task.failed], channels: [im, email, inapp]}
checkpoint: "step-level(per_requirement)"
```

### US-303 ｜ 车载应用工程师 ｜ 跨车型分支差异矩阵 ｜ review ｜ P0

```yaml
id: US-303
title: 跨车型分支差异矩阵
task_type: review
domain_cell: rnd
priority: P0
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  branches: {type: list[str], len: "2..8"}
  interface_baseline_ref: {type: str}
  dimensions: {type: list[enum], values: [interface_sig, resource_key, config_item], default: [interface_sig, config_item]}
  diff_mode: {type: enum, values: [semantic, textual], default: semantic}
  safety_review_flag: {type: bool, default: true}
context_refs:
  - snapshot:s3://${project_space}/input/branches.tar.zst
  - mcp:gitlab#get_file            # P1 增强，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [workdir, baseline]}
  - {id: s2, uses: branch_diff_matrix, fan_out: branches, depends_on: [s1], inputs: {workdir: "s1.workdir", baseline: "s1.baseline", dimensions: "${dimensions}", mode: "${diff_mode}"}, outputs: [impact-matrix.csv, per-model-summary.json], checkpoint: per_model}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [per-model-summary.json], prompt: "标注需功能安全复核的车型，禁止建议自动合并"}, outputs: [impact-summary.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [impact-matrix.csv, impact-summary.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-303/", note: 水印}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_model)"
```

### US-304 ｜ 车载应用工程师 ｜ OTA 失败日志聚类与版本归因 ｜ data ｜ P1

```yaml
id: US-304
title: OTA 失败日志聚类与版本归因
task_type: data
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  ota_week: {type: date_range}
  model_filter: {type: list[str], optional: true}
  error_code_filter: {type: list[str], optional: true}
  cluster_min_size: {type: int, min: 5, default: 20}
  edge_redaction: {type: list[enum], values: [vin, location], default: [vin, location]}
  top_n: {type: int, max: 20, default: 10}
context_refs:
  - mcp:ota#get_failure_summary    # 只读，脱敏摘要
  - mcp:gitlab#get_release         # 版本清单，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, edge_redact: "${edge_redaction}"}, outputs: [logs, versions]}
  - {id: s2, uses: event_log_cluster, depends_on: [s1], inputs: {profile: ota, logs: "s1.logs", version: "s1.versions", min_size: "${cluster_min_size}"}, outputs: [clusters.json, samples.json], checkpoint: per_day}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [clusters.json, samples.json], summary_only: true, prompt: "归因包/网络/分区，给回滚建议但不操作 OTA"}, outputs: [failure-modes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [clusters.json, failure-modes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-304/"}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_day)"
```

## 4.2 硬件与结构（US-305..US-308）

### US-305 ｜ 硬件工程师 ｜ 缺料替代器件批量比对 ｜ review ｜ P0

```yaml
id: US-305
title: 缺料替代器件批量比对
task_type: review
domain_cell: rnd
priority: P0
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  bom_uri: {type: uri}
  candidate_list_uri: {type: uri}
  required_certs: {type: list[str], default: [AEC-Q100, AEC-Q101]}
  compare_dimensions: {type: list[enum], values: [electrical, package, temp_grade, certification, lifecycle], default: [electrical, package, temp_grade, certification]}
  grade_scale: {type: enum, values: [direct, verify, reject]}
context_refs:
  - snapshot:${bom_uri}
  - snapshot:${candidate_list_uri}
  - mcp:plm#get_item              # P1，只读
  - mcp:componentdb#get_datasheet # 器件库，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [bom, candidates, params]}
  - {id: s2, uses: component_alternate_check, fan_out: bom.shortage_items, depends_on: [s1], inputs: {bom: "s1.bom", candidates: "s1.candidates", certs: "${required_certs}", dims: "${compare_dimensions}"}, outputs: [alternate-report.xlsx], checkpoint: false}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [alternate-report.xlsx], prompt: "标注安全相关电路的 FUSA/EMC 复核需求，禁止自动改 BOM"}, outputs: [review-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [alternate-report.xlsx, review-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false, note: L3 默认禁下载}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_item)"
```

### US-306 ｜ 硬件工程师 ｜ 原理图降额与 EMC 检查清单复核 ｜ review ｜ P1

```yaml
id: US-306
title: 原理图降额与 EMC 检查清单复核
task_type: review
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  netlist_uri: {type: uri}
  derating_spec_ref: {type: str}
  emc_checklist_ref: {type: str}
  device_params_uri: {type: uri}
  safety_circuit_tags: {type: list[str], optional: true}
context_refs:
  - snapshot:${netlist_uri}
  - mcp:plm#get_document           # 只读
  - mcp:componentdb#get_params     # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [netlist, specs, checklist]}
  - {id: s2, uses: design_checklist_review, depends_on: [s1], inputs: {netlist: "s1.netlist", derating: "s1.specs", emc: "s1.checklist"}, outputs: [design-review.md, checklist.json], checkpoint: false}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [design-review.md], prompt: "列出位号/余量/规范条款，标注需硬件负责人签批"}, outputs: [review-summary.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [design-review.md, checklist.json, review-summary.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-306/"}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_device)"
```

### US-307 ｜ 结构工程师 ｜ ECN 变更影响面与 BOM 联动清单 ｜ data ｜ P0

```yaml
id: US-307
title: ECN 变更影响面与 BOM 联动清单
task_type: data
domain_cell: rnd
priority: P0
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  ecn_list_uri: {type: uri}
  bom_uri: {type: uri}
  drawing_index_uri: {type: uri}
  weeks: {type: int, min: 1, max: 8, default: 1}
  distinguish_doc_change: {type: bool, default: true}
context_refs:
  - snapshot:${ecn_list_uri}
  - snapshot:${bom_uri}
  - snapshot:${drawing_index_uri}
  - mcp:plm#list_ecn              # P1，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [ecns, bom, drawings]}
  - {id: s2, uses: ecn_impact_analysis, fan_out: ecns, depends_on: [s1], inputs: {mode: bom, ecn: "s1.ecns", bom: "s1.bom", drawings: "s1.drawings"}, outputs: [ecn-impact.xlsx], checkpoint: per_ecn}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [ecn-impact.xlsx], prompt: "区分文档变更与实物变更，跨车型列出并标各项目空间"}, outputs: [impact-summary.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [ecn-impact.xlsx, impact-summary.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_ecn)"
```

### US-308 ｜ 结构工程师 ｜ DMU 干涉与轻量化案例检索 ｜ review ｜ P1

```yaml
id: US-308
title: DMU 干涉与轻量化案例检索
task_type: review
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  assembly_id: {type: str}
  dmu_report_uri: {type: uri}
  knowledge_scope: {type: str}
  top_n: {type: int, max: 50, default: 20}
  restrict_cross_bu: {type: bool, default: true}
context_refs:
  - snapshot:${dmu_report_uri}
  - mcp:plm#get_assembly           # 只读
  - mcp:knowledgebase#search      # 只读，项目空间内
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [dmu, attrs, cases]}
  - {id: s2, uses: dmu_interference_summary, depends_on: [s1], inputs: {dmu: "s1.dmu", top_n: "${top_n}"}, outputs: [interference-summary.md]}
  - {id: s3, uses: benchmark_matrix, depends_on: [s2], inputs: {profile: lightweight_case, cases: "s1.cases", scope: "${knowledge_scope}"}, outputs: [case-reuse.xlsx], checkpoint: false}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [interference-summary.md, case-reuse.xlsx], prompt: "受限案例只显示数量不泄露内容"}, outputs: [report.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [interference-summary.md, case-reuse.xlsx, report.md], outputs: [artifact_manifest]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-308/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_assembly)"
```

## 4.3 工艺与制造研发（US-309..US-311）

### US-309 ｜ 工艺工程师 ｜ PFMEA/控制计划/作业指导书一致性核对 ｜ review ｜ P0

```yaml
id: US-309
title: PFMEA/控制计划/作业指导书一致性核对
task_type: review
domain_cell: rnd
priority: P0
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  pfmea_uri: {type: uri}
  control_plan_uri: {type: uri}
  work_instruction_uri: {type: uri}
  process_list_uri: {type: uri}
  version_guard: {type: bool, default: true}
context_refs:
  - snapshot:${pfmea_uri}
  - snapshot:${control_plan_uri}
  - snapshot:${work_instruction_uri}
  - snapshot:${process_list_uri}
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [pfmea, cp, wi, processes]}
  - {id: s2, uses: doc_transform, depends_on: [s1], inputs: {inputs: [pfmea, cp, wi], target: structured_json}, outputs: [pfmea.json, cp.json, wi.json]}
  - {id: s3, uses: process_doc_consistency, fan_out: processes, depends_on: [s2], inputs: {pfmea: "s2.pfmea.json", cp: "s2.cp.json", wi: "s2.wi.json", version_guard: "${version_guard}"}, outputs: [consistency-gaps.xlsx], checkpoint: per_file}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [consistency-gaps.xlsx], prompt: "版本不一致优先提示并暂停结论"}, outputs: [revision-suggestions.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [consistency-gaps.xlsx, revision-suggestions.md], outputs: [artifact_manifest]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_file)"
```

### US-310 ｜ 工艺工程师 ｜ PFMEA 草稿与历史失效复用 ｜ doc ｜ P1

```yaml
id: US-310
title: PFMEA 草稿与历史失效复用
task_type: doc
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  process_types: {type: list[str], len: "1..80"}
  history_scope: {type: enum, values: [project, bu, group], default: bu}
  min_confidence: {type: float, min: 0, max: 1, default: 0.6}
  s_o_d_suggest: {type: bool, default: true}
context_refs:
  - mcp:qms#get_8d                # 只读
  - mcp:plm#get_pfmea_history     # 只读
  - mcp:knowledgebase#search      # 工艺知识库，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, scope: "${history_scope}"}, outputs: [history_8d, history_pfmea, kb]}
  - {id: s2, uses: pfmea_draft, fan_out: process_types, depends_on: [s1], inputs: {history: [s1.history_8d, s1.history_pfmea], kb: "s1.kb", min_conf: "${min_confidence}"}, outputs: [pfmea-draft.xlsx], checkpoint: per_process}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [pfmea-draft.xlsx], prompt: "附来源(项目/年份/8D)，S/O/D 标注需工艺与质量确认"}, outputs: [draft-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [pfmea-draft.xlsx, draft-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-310/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_process)"
```

### US-311 ｜ 工艺工程师 ｜ 工艺参数窗口统计与跨工厂差异 ｜ data ｜ P1

```yaml
id: US-311
title: 工艺参数窗口统计与跨工厂差异
task_type: data
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  factories: {type: list[str], len: "1..10"}
  parameters: {type: list[str], len: "1..50"}
  lookback_days: {type: int, min: 7, max: 180, default: 90}
  cpk_drift_weeks: {type: int, default: 4}
  raw_detail_ttl: {type: enum, values: [ephemeral_volume], default: ephemeral_volume}
context_refs:
  - mcp:mes#get_process_params     # 只读
  - mcp:spc#query_series           # 只读
  - mcp:datalake#query             # 只读视图
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, factories: "${factories}"}, outputs: [dataset_ref]}
  - {id: s2, uses: data_query, depends_on: [s1], inputs: {dataset: "s1.dataset_ref", readonly: true, ttl: "${raw_detail_ttl}"}, outputs: [aggregates.json], checkpoint: per_factory}
  - {id: s3, uses: process_statistics_review, depends_on: [s2], inputs: {mode: window, stats: "s2.aggregates.json", params: "${parameters}", drift_weeks: "${cpk_drift_weeks}"}, outputs: [parameter-window.md], checkpoint: per_param}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [parameter-window.md], summary_only: true, prompt: "只基于聚合统计给漂移预警与原因候选，不调参"}, outputs: [window-advice.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [parameter-window.md, window-advice.md], outputs: [artifact_manifest], note: 任务结束加密擦除临时明细卷}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false, note: 仅聚合产物，仍按 L3 管控}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_factory|per_param)"
```

## 4.4 测试、标定与功能安全（US-312..US-318）

### US-312 ｜ 测试工程师 ｜ 试验报告批量结构化与结论抽取 ｜ doc ｜ P0

```yaml
id: US-312
title: 试验报告批量结构化与结论抽取
task_type: doc
domain_cell: rnd
priority: P0
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  report_pack_uri: {type: uri}
  project_index: {type: str}
  report_types: {type: list[enum], values: [DV, PV, HIL, SIL, road]}
  extract_schema: {type: enum, values: [dvpv, generic], default: dvpv}
  keep_sequence: {type: bool, default: true}
context_refs:
  - snapshot:${report_pack_uri}
  - mcp:testmgmt#get_report        # P1，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [reports]}
  - {id: s2, uses: doc_transform, fan_out: reports, depends_on: [s1], inputs: {inputs: reports, target: structured_json}, outputs: [normalized.json], checkpoint: per_batch}
  - {id: s3, uses: report_extract, depends_on: [s2], inputs: {schema: "${extract_schema}", docs: "s2.normalized.json", keep_sequence: "${keep_sequence}"}, outputs: [test-summary.xlsx, per-report.json], checkpoint: per_batch}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [per-report.json], prompt: "保留复测结论与时间顺序，不合并；受限页标记"}, outputs: [extract-notes.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [test-summary.xlsx, per-report.json, extract-notes.md], outputs: [artifact_manifest]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_batch)"
```

### US-313 ｜ 测试工程师 ｜ 路试/HIL 失效日志聚类 ｜ data ｜ P1

```yaml
id: US-313
title: 路试/HIL 失效日志聚类
task_type: data
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  road_log_uri: {type: uri}
  hil_records_uri: {type: uri}
  time_window: {type: date_range}
  cluster_params: {type: object, note: "特征/距离/最小簇"}
  geo_generalize_level: {type: enum, values: [city, province], default: city}
context_refs:
  - snapshot:${road_log_uri}
  - snapshot:${hil_records_uri}
  - mcp:testdata#query             # 只读
  - mcp:qms#get_incident           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, geo_generalize: "${geo_generalize_level}"}, outputs: [logs, hil]}
  - {id: s2, uses: event_log_cluster, depends_on: [s1], inputs: {profile: road_hil, logs: "s1.logs", hil: "s1.hil", params: "${cluster_params}"}, outputs: [failure-clusters.json, representative.json], checkpoint: per_day}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [failure-clusters.json], summary_only: true, prompt: "Top15 失效模式含复现率/工况/ECU；相似不同根因给区分特征"}, outputs: [failure-clusters.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [failure-clusters.json, failure-clusters.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-313/"}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_day|per_model)"
```

### US-314 ｜ 测试工程师 ｜ 基于需求与 diff 生成测试用例草案 ｜ code_dev ｜ P1

```yaml
id: US-314
title: 基于需求与 diff 生成测试用例草案
task_type: code_dev
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  requirement_ids: {type: list[str], len: "1..50"}
  diff_uri: {type: uri}
  test_level: {type: enum, values: [unit, integration, system], default: system}
  include_asil: {type: bool, default: true}
  cases_per_requirement: {type: int, min: 2, max: 10, default: 3}
context_refs:
  - snapshot:${diff_uri}
  - mcp:alm#get_requirement        # 只读
  - mcp:gitlab#get_diff            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [requirements, diff]}
  - {id: s2, uses: testcase_draft, fan_out: requirement_ids, depends_on: [s1], inputs: {req: "s1.requirements", diff: "s1.diff", level: "${test_level}", n: "${cases_per_requirement}", asil: "${include_asil}"}, outputs: [testcases.md, coverage-map.csv], checkpoint: per_requirement}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [testcases.md], prompt: "重构无行为变化标低增量价值；ASIL 标注需功能安全评审"}, outputs: [case-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [testcases.md, coverage-map.csv, case-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-314/", note: 仅草稿，不写测试管理系统}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_requirement)"
```

### US-315 ｜ 标定工程师 ｜ 标定 MAP 版本差异与报告 ｜ data ｜ P0

```yaml
id: US-315
title: 标定 MAP 版本差异与报告
task_type: data
domain_cell: rnd
priority: P0
clearance: L4
window: rnd-default
params_schema:
  extends: CommonEnvelope
  version_a_uri: {type: uri}
  version_b_uri: {type: uri}
  a2l_uri: {type: uri}
  module_filter: {type: list[str], optional: true}
  safety_thresholds: {type: object}
  model_input: {type: enum, values: [stats_summary_only], default: stats_summary_only}
context_refs:
  - snapshot:${version_a_uri}
  - snapshot:${version_b_uri}
  - snapshot:${a2l_uri}
  - mcp:cal#get_map_metadata       # 只读元数据
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, isolated_node: true}, outputs: [workdir]}
  - {id: s2, uses: code_run, depends_on: [s1], inputs: {image: "cal-diff-isolated", note: "原始 MAP 不落持久盘，仅解析到内存/临时加密卷"}, outputs: [raw_diff.bin]}
  - {id: s3, uses: map_diff_report, fan_out: module_filter, depends_on: [s2], inputs: {diff: "s2.raw_diff.bin", a2l: "s1.a2l", thresholds: "${safety_thresholds}"}, outputs: [cal-diff.md, diff.csv, stats.json], checkpoint: per_module}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [stats.json], summary_only: true, prompt: "只据统计摘要组织报告，禁止接收原始 MAP"}, outputs: [cal-diff-narrative.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [cal-diff.md, diff.csv, cal-diff-narrative.md], outputs: [artifact_manifest], note: L4 产物不可导出}
  - {id: s6, uses: approval_gate, depends_on: [s5], inputs: {policy: four_eyes, note: "双人审批记录进审计链"}, outputs: [approval_record]}
distribution:
  - {kind: console, note: 仅受控终端预览，不可批量导出}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [inapp, email]}
checkpoint: "step-level(per_module)"
```

### US-316 ｜ 标定工程师 ｜ 工况回放切片与标定报告草稿 ｜ data ｜ P1

```yaml
id: US-316
title: 工况回放切片与标定报告草稿
task_type: data
domain_cell: rnd
priority: P1
clearance: L4
window: rnd-default
params_schema:
  extends: CommonEnvelope
  test_session_id: {type: str}
  event_types: {type: list[enum], values: [accel, climb, thermal, decel]}
  alignment_version: {type: str}
  statistic_keys: {type: list[str]}
context_refs:
  - mcp:testdata#query             # 只读
  - mcp:cal#get_map_metadata       # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, isolated_node: true}, outputs: [session]}
  - {id: s2, uses: condition_slice_report, fan_out: event_types, depends_on: [s1], inputs: {session: "s1.session", events: "${event_types}", version: "${alignment_version}", stats: "${statistic_keys}"}, outputs: [cal-report.md, slice-index.json], checkpoint: per_test}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [slice-index.json], summary_only: true, prompt: "每段关键参数统计，标明版本与时间窗"}, outputs: [cal-report-narrative.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [cal-report.md, slice-index.json, cal-report-narrative.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: four_eyes}, outputs: [approval_record]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console, note: L4 仅受控预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_test)"
```

### US-317 ｜ 功能安全工程师 ｜ 安全需求追溯矩阵与缺口清单 ｜ review ｜ P1

```yaml
id: US-317
title: 安全需求追溯矩阵与缺口清单
task_type: review
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  safety_requirements_ref: {type: str}
  design_ref: {type: str}
  evidence_ref: {type: str}
  asil_filter: {type: list[enum], values: [A, B, C, D], default: [C, D]}
  standard: {type: enum, values: [iso26262], default: iso26262}
context_refs:
  - mcp:alm#get_requirement        # 只读
  - mcp:plm#get_design             # 只读
  - mcp:qms#get_test_evidence      # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [reqs, design, evidence]}
  - {id: s2, uses: traceability_matrix, fan_out: asil_filter, depends_on: [s1], inputs: {standard: iso26262, req: "s1.reqs", design: "s1.design", evidence: "s1.evidence"}, outputs: [safety-trace.xlsx, gaps.md], checkpoint: per_safety_goal}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [gaps.md], prompt: "阻断级缺口引用 ISO 26262 条款，全页带草稿水印"}, outputs: [gap-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [safety-trace.xlsx, gaps.md, gap-notes.md], outputs: [artifact_manifest], note: 每页水印“草稿，需安全经理签批”}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_safety_goal)"
```

### US-318 ｜ 功能安全工程师 ｜ HARA 与安全案例章节草稿 ｜ doc ｜ P2

```yaml
id: US-318
title: HARA 与安全案例章节草稿
task_type: doc
domain_cell: rnd
priority: P2
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  architecture_change_doc_uri: {type: uri}
  historical_hara_ref: {type: str}
  incident_db_ref: {type: str}
  functions: {type: list[str], len: "1..30"}
context_refs:
  - snapshot:${architecture_change_doc_uri}
  - mcp:alm#get_hara               # 只读
  - mcp:incident#query             # 事故库，域内
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [arch, hara, incidents]}
  - {id: s2, uses: hara_draft, fan_out: functions, depends_on: [s1], inputs: {arch: "s1.arch", hara: "s1.hara", incidents: "s1.incidents"}, outputs: [hara-candidates.xlsx, safety-case-draft.md], checkpoint: per_function}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [hara-candidates.xlsx], prompt: "附历史来源与差异，不复制评分；标注需 HARA 评审会确认"}, outputs: [draft-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [hara-candidates.xlsx, safety-case-draft.md, draft-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_function)"
```

## 4.5 NVH、CAE 与知识产权（US-319..US-325）

### US-319 ｜ NVH 工程师 ｜ 试验报告批量生成与问题聚类 ｜ doc ｜ P0

```yaml
id: US-319
title: NVH 试验报告批量生成与问题聚类
task_type: doc
domain_cell: rnd
priority: P0
clearance: L2
window: rnd-default
params_schema:
  extends: CommonEnvelope
  test_data_uri: {type: uri}
  report_template_ref: {type: str}
  measurement_points: {type: list[str]}
  freq_bands: {type: list[str], default: [road_noise, wind_noise, powertrain]}
context_refs:
  - snapshot:${test_data_uri}
  - snapshot:${report_template_ref}
  - mcp:testdata#query             # P1，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [data, template]}
  - {id: s2, uses: nvh_report_gen, fan_out: measurement_points, depends_on: [s1], inputs: {data: "s1.data", template: "s1.template", bands: "${freq_bands}"}, outputs: [nvh-report.pptx, issues.csv], checkpoint: per_project}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [issues.csv], prompt: "聚类路噪/风噪/动力总成；缺背景噪声标数据不完整并跳过结论"}, outputs: [issue-clusters.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [nvh-report.pptx, issues.csv, issue-clusters.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-319/", note: 水印}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_project)"
```

### US-320 ｜ NVH 工程师 ｜ 竞品 NVH 对标与目标值建议 ｜ review ｜ P1

```yaml
id: US-320
title: 竞品 NVH 对标与目标值建议
task_type: review
domain_cell: rnd
priority: P1
clearance: L2
window: rnd-default
params_schema:
  extends: CommonEnvelope
  competitor_ids: {type: list[str], len: "1..10"}
  internal_models: {type: list[str]}
  conditions: {type: list[enum], values: [idle, accel, road_noise, wind_noise]}
  percentiles: {type: list[int], default: [5, 50, 95]}
  source_license_required: {type: bool, default: true}
context_refs:
  - mcp:competitor#query           # 只读
  - mcp:testdata#query             # 只读
  - mcp:plm#get_target             # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, license_filter: "${source_license_required}"}, outputs: [competitors, internal, targets]}
  - {id: s2, uses: benchmark_matrix, depends_on: [s1], inputs: {profile: nvh, competitors: "s1.competitors", internal: "s1.internal", conditions: "${conditions}", percentiles: "${percentiles}"}, outputs: [benchmark.xlsx, targets.md]}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [benchmark.xlsx, targets.md], prompt: "非授权渠道数据不纳入并说明合规限制；目标值附达成率与风险"}, outputs: [target-narrative.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [benchmark.xlsx, targets.md, target-narrative.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-320/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_competitor)"
```

### US-321 ｜ CAE 工程师 ｜ 仿真结果后处理与报告自动生成 ｜ data ｜ P0

```yaml
id: US-321
title: CAE 仿真结果后处理与报告生成
task_type: data
domain_cell: rnd
priority: P0
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  solver_output_uri: {type: uri}
  baseline_uri: {type: uri}
  result_type: {type: enum, values: [crash, cfd, thermal, strength]}
  metrics: {type: list[str], default: [intrusion, accel_peak, energy_curve]}
  fail_on_corrupt: {type: bool, default: true}
context_refs:
  - snapshot:${solver_output_uri}
  - snapshot:${baseline_uri}
  - mcp:simdata#get_result_metadata # P1，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [result_files, baseline]}
  - {id: s2, uses: cae_postprocess, fan_out: metrics, depends_on: [s1], inputs: {files: "s1.result_files", baseline: "s1.baseline", type: "${result_type}", metrics: "${metrics}", fail_fast: "${fail_on_corrupt}"}, outputs: [cae-report.pptx, metrics.json], checkpoint: per_condition}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [metrics.json], prompt: "指标可追溯到文件；安全相关结构标需 CAE 负责人复核"}, outputs: [report-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [cae-report.pptx, metrics.json, report-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_condition)"
```

### US-322 ｜ CAE 工程师 ｜ 网格质量与模型一致性检查 ｜ review ｜ P1

```yaml
id: US-322
title: 网格质量与模型一致性检查
task_type: review
domain_cell: rnd
priority: P1
clearance: L3
window: rnd-default
params_schema:
  extends: CommonEnvelope
  model_ids: {type: list[str], len: "1..50"}
  material_lib_ref: {type: str}
  check_categories: {type: list[enum], values: [mesh_quality, material_missing, boundary_anomaly]}
  block_on_fatal: {type: bool, default: true}
context_refs:
  - mcp:simdata#get_model_metadata # 只读
  - mcp:materiallib#get_params     # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [models, material_lib]}
  - {id: s2, uses: model_quality_check, fan_out: model_ids, depends_on: [s1], inputs: {models: "s1.models", matlib: "s1.material_lib", categories: "${check_categories}"}, outputs: [model-check.md], checkpoint: per_model}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [model-check.md], prompt: "阻断问题建议禁止提交求解并说明依据"}, outputs: [check-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [model-check.md, check-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-322/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_model)"
```

### US-323 ｜ 专利工程师 ｜ 技术交底书初稿与同族检索 ｜ doc ｜ P0

```yaml
id: US-323
title: 技术交底书初稿与同族检索
task_type: doc
domain_cell: rnd
priority: P0
clearance: L4
window: rnd-default
params_schema:
  extends: CommonEnvelope
  technical_scheme_uri: {type: uri}
  patent_db_scope: {type: enum, values: [internal_only], default: internal_only}
  top_k: {type: int, max: 20, default: 10}
  unpublished_flag: {type: bool, default: true}
  output_sections: {type: list[str], default: [技术问题, 技术方案, 实施例, 权利要求草案]}
context_refs:
  - snapshot:${technical_scheme_uri}
  - mcp:patent#search_internal     # 内部专利库，绝密
  - mcp:plm#get_document           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, no_egress: true}, outputs: [scheme, patents]}
  - {id: s2, uses: patent_disclosure_draft, depends_on: [s1], inputs: {scheme: "s1.scheme", patents: "s1.patents", top_k: "${top_k}", sections: "${output_sections}"}, outputs: [disclosure-draft.md, prior-art.xlsx], checkpoint: per_scheme}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [disclosure-draft.md], prompt: "仅域内检索；模型不记录 prompt/response（绝密）"}, outputs: [draft-notes.md], note: 仅元数据留痕}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [disclosure-draft.md, prior-art.xlsx, draft-notes.md], outputs: [artifact_manifest], note: L4 产物不可导出}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: four_eyes}, outputs: [approval_record]}
distribution:
  - {kind: console, note: 仅受控终端预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_scheme)"
```

### US-324 ｜ 专利工程师 ｜ 审查意见（OA）答复要点与对比文件分析 ｜ doc ｜ P1

```yaml
id: US-324
title: 审查意见(OA)答复要点与对比文件分析
task_type: doc
domain_cell: rnd
priority: P1
clearance: L4
window: rnd-default
params_schema:
  extends: CommonEnvelope
  oa_text_uri: {type: uri}
  application_uri: {type: uri}
  comparison_docs: {type: list[uri]}
  claim_amend_scope: {type: enum, values: [no_broadening], default: no_broadening}
context_refs:
  - snapshot:${oa_text_uri}
  - snapshot:${application_uri}
  - mcp:patent#get_family          # 只读，内部
  - mcp:oa#get_document            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, no_egress: true}, outputs: [oa, application, comparison]}
  - {id: s2, uses: oa_response_draft, fan_out: comparison_docs, depends_on: [s1], inputs: {oa: "s1.oa", app: "s1.application", comparison: "s1.comparison", amend_scope: "${claim_amend_scope}"}, outputs: [oa-response-draft.md, claim-amendments.md], checkpoint: per_oa}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [oa-response-draft.md], prompt: "逐条答复策略与证据段落；修改附前后对照，禁超范围"}, outputs: [response-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [oa-response-draft.md, claim-amendments.md, response-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: four_eyes}, outputs: [approval_record]}
distribution:
  - {kind: console, note: L4 仅受控预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_oa)"
```

### US-325 ｜ 专利工程师 ｜ FTO 侵权比对与风险分级 ｜ review ｜ P2

```yaml
id: US-325
title: FTO 侵权比对与风险分级
task_type: review
domain_cell: rnd
priority: P2
clearance: L4
window: rnd-default
params_schema:
  extends: CommonEnvelope
  feature_table_uri: {type: uri}
  target_markets: {type: list[str]}
  patent_scope: {type: enum, values: [internal, internal_plus_metadata]}
  legal_status_check: {type: bool, default: true}
context_refs:
  - snapshot:${feature_table_uri}
  - mcp:patent#search_internal     # 域内
  - mcp:patent#get_metadata        # 已购外部元数据，P2
  - mcp:plm#get_product            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, no_egress: true}, outputs: [features, patents, product]}
  - {id: s2, uses: fto_analysis, fan_out: features, depends_on: [s1], inputs: {features: "s1.features", patents: "s1.patents", markets: "${target_markets}", legal: "${legal_status_check}"}, outputs: [fto-report.xlsx, risk-memo.md], checkpoint: per_product}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [risk-memo.md], prompt: "标注需专利律师与法务复核，不用于对外答复"}, outputs: [risk-narrative.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [fto-report.xlsx, risk-memo.md, risk-narrative.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: four_eyes}, outputs: [approval_record]}
distribution:
  - {kind: console, note: L4 仅受控预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_product)"
```

## 4.6 技术文档、电芯与半导体（US-326..US-332）

### US-326 ｜ 技术文档工程师 ｜ ECN 驱动的维修手册同步 ｜ doc ｜ P0

```yaml
id: US-326
title: ECN 驱动的维修手册同步
task_type: doc
domain_cell: rnd
priority: P0
clearance: L2
window: rnd-default
params_schema:
  extends: CommonEnvelope
  ecn_list_uri: {type: uri}
  manual_source_uri: {type: uri}
  drawing_index_uri: {type: uri}
  revision_scope: {type: enum, values: [full, changed_only], default: changed_only}
  safety_warning_guard: {type: bool, default: true}
context_refs:
  - snapshot:${ecn_list_uri}
  - snapshot:${manual_source_uri}
  - snapshot:${drawing_index_uri}
  - mcp:plm#list_ecn              # P1，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [ecns, manual, drawings]}
  - {id: s2, uses: ecn_impact_analysis, fan_out: ecns, depends_on: [s1], inputs: {mode: manual, ecn: "s1.ecns", manual: "s1.manual", drawings: "s1.drawings"}, outputs: [manual-diff.md, affected-sections.json], checkpoint: per_manual}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [manual-diff.md], prompt: "仅备件价格变更只改备件表；安全警告章节须人工确认"}, outputs: [revision-plan.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [manual-diff.md, affected-sections.json, revision-plan.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: two_party, note: 安全警告章节人工确认后发布}, outputs: [approval_record]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-326/", note: 水印}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_manual)"
```

### US-327 ｜ 技术文档工程师 ｜ 多语言手册草稿与术语一致性 ｜ doc ｜ P1

```yaml
id: US-327
title: 多语言手册草稿与术语一致性
task_type: doc
domain_cell: rnd
priority: P1
clearance: L2
window: rnd-default
params_schema:
  extends: CommonEnvelope
  source_revision_uri: {type: uri}
  target_languages: {type: list[enum], values: [en, th, es, pt, de, fr, ja, ko]}
  glossary_uri: {type: uri}
  warning_template_ref: {type: str}
  auto_publish: {type: bool, default: false}
context_refs:
  - snapshot:${source_revision_uri}
  - snapshot:${glossary_uri}
  - mcp:doclib#get_document        # 只读
  - mcp:translation#get_terms      # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [source, glossary]}
  - {id: s2, uses: multilingual_draft, fan_out: target_languages, depends_on: [s1], inputs: {source: "s1.source", glossary: "s1.glossary", template: "${warning_template_ref}"}, outputs: [drafts/, terminology-issues.csv], checkpoint: per_language}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [terminology-issues.csv], prompt: "未知术语保留原文并列入待确认；警告语必须匹配受控模板"}, outputs: [terminology-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [terminology-issues.csv, terminology-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-327/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_language)"
```

### US-328 ｜ 技术文档工程师 ｜ 电路图/备件目录与 BOM 一致性核对 ｜ data ｜ P1

```yaml
id: US-328
title: 电路图/备件目录与 BOM 一致性核对
task_type: data
domain_cell: rnd
priority: P1
clearance: L2
window: rnd-default
params_schema:
  extends: CommonEnvelope
  bom_uri: {type: uri}
  spare_catalog_uri: {type: uri}
  drawing_index_uri: {type: uri}
  model_filter: {type: list[str], optional: true}
  safety_part_tag_ref: {type: str, optional: true}
context_refs:
  - snapshot:${bom_uri}
  - snapshot:${spare_catalog_uri}
  - snapshot:${drawing_index_uri}
  - mcp:plm#get_bom                 # 只读
  - mcp:spare#get_catalog           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [bom, catalog, drawings]}
  - {id: s2, uses: bom_consistency_check, fan_out: model_filter, depends_on: [s1], inputs: {bom: "s1.bom", catalog: "s1.catalog", drawings: "s1.drawings"}, outputs: [bom-spare-gap.xlsx], checkpoint: per_model}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [bom-spare-gap.xlsx], prompt: "安全件标需售后工程确认；停产备件标替代与生效车型"}, outputs: [gap-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [bom-spare-gap.xlsx, gap-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-328/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_model)"
```

### US-329 ｜ 电芯研发工程师 ｜ 实验数据清洗与配方对比 ｜ data ｜ P0

```yaml
id: US-329
title: 实验数据清洗与配方对比
task_type: data
domain_cell: rnd
priority: P0
clearance: L4
window: rnd-default
params_schema:
  extends: CommonEnvelope
  lims_export_uri: {type: uri}
  formula_scope: {type: list[str], len: "1..50"}
  metrics: {type: list[enum], values: [capacity, resistance, cycle, rate], default: [capacity, resistance, cycle, rate]}
  batch_filter: {type: str, optional: true}
  no_interpolation: {type: bool, default: true}
context_refs:
  - snapshot:${lims_export_uri}
  - mcp:lims#get_experiments       # 绝密，只读
  - mcp:plm#get_formula            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, isolated_tenant: true}, outputs: [raw]}
  - {id: s2, uses: experiment_data_clean, fan_out: formula_scope, depends_on: [s1], inputs: {raw: "s1.raw", metrics: "${metrics}", no_interp: "${no_interpolation}"}, outputs: [formula-compare.xlsx, quality-flags.json], checkpoint: per_batch}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [quality-flags.json], summary_only: true, prompt: "模型只看统计特征与脱敏标签，不看配方原文"}, outputs: [compare-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [formula-compare.xlsx, compare-notes.md], outputs: [artifact_manifest], note: L4 含配方比例，双人授权才可下载}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: dual_control}, outputs: [approval_record]}
distribution:
  - {kind: console, note: 项目组可见，下载需双人授权+水印}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [inapp, email]}
checkpoint: "step-level(per_batch)"
```

### US-330 ｜ 电芯研发工程师 ｜ 失效电芯 FA 报告与根因候选 ｜ review ｜ P1

```yaml
id: US-330
title: 失效电芯 FA 报告与根因候选
task_type: review
domain_cell: rnd
priority: P1
clearance: L4
window: rnd-default
params_schema:
  extends: CommonEnvelope
  failure_sample_ids: {type: list[str], len: "1..50"}
  lims_scope: {type: str}
  sem_eds_uri: {type: uri}
  process_record_scope: {type: str}
  min_root_causes: {type: int, default: 3}
context_refs:
  - mcp:lims#get_experiments       # 只读
  - snapshot:${sem_eds_uri}
  - mcp:mes#get_process_record     # 只读
  - mcp:testdata#query             # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, isolated_tenant: true}, outputs: [records]}
  - {id: s2, uses: fa_report_gen, fan_out: failure_sample_ids, depends_on: [s1], inputs: {records: "s1.records", min_rc: "${min_root_causes}"}, outputs: [fa-report.md, root-cause-candidates.csv], checkpoint: per_sample}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [root-cause-candidates.csv], prompt: "涉及工艺参数附工序与窗口；安全失效标三方评审，不判定责任"}, outputs: [rc-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [fa-report.md, root-cause-candidates.csv, rc-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console, note: L4 仅受控预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_sample)"
```

### US-331 ｜ 半导体工程师 ｜ DRC/DFT 检查报告分级与测试向量审查 ｜ review ｜ P1

```yaml
id: US-331
title: DRC/DFT 检查报告分级与测试向量审查
task_type: review
domain_cell: semi
priority: P1
clearance: L4
window: semi-window
params_schema:
  extends: CommonEnvelope
  drc_report_uri: {type: uri}
  vector_list_uri: {type: uri}
  waiver_db_ref: {type: str}
  severity_map: {type: object}
  top_n: {type: int, default: 30}
  receive_gds: {type: bool, default: false, note: 平台不接收 GDS/网表}
context_refs:
  - snapshot:${drc_report_uri}     # EDA 导出报告（离线摆渡）
  - snapshot:${vector_list_uri}
  - mcp:eda#get_report             # 离线只读
  - mcp:waiver#get_records         # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [drc, vectors, waivers]}
  - {id: s2, uses: drc_dft_triage, depends_on: [s1], inputs: {drc: "s1.drc", vectors: "s1.vectors", waivers: "s1.waivers", top_n: "${top_n}"}, outputs: [drc-triage.md, vector-review.csv], checkpoint: per_report}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [drc-triage.md, vector-review.csv], prompt: "按规则/区域/严重度聚合 Top30；已知 waiver 归已豁免；不生成 GDS/网表"}, outputs: [triage-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [drc-triage.md, vector-review.csv, triage-notes.md], outputs: [artifact_manifest], note: L4 不可导出}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console, note: 隔离节点受控预览}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [inapp]}
checkpoint: "step-level(per_report)"
```

### US-332 ｜ 半导体工程师 ｜ AEC-Q 可靠性报告结构化与趋势 ｜ doc ｜ P2

```yaml
id: US-332
title: AEC-Q 可靠性报告结构化与趋势
task_type: doc
domain_cell: semi
priority: P2
clearance: L4
window: semi-window
params_schema:
  extends: CommonEnvelope
  reliability_pack_uri: {type: uri}
  device_families: {type: list[str]}
  test_types: {type: list[enum], values: [HTOL, THB, TC, HAST]}
  baseline_ref: {type: str}
  customer_anonymize: {type: bool, default: true}
context_refs:
  - snapshot:${reliability_pack_uri}
  - mcp:reliability#get_report     # 离线导出
  - mcp:plm#get_document           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [reports]}
  - {id: s2, uses: doc_transform, fan_out: reports, depends_on: [s1], inputs: {inputs: reports, target: structured_json}, outputs: [normalized.json], checkpoint: per_device_family}
  - {id: s3, uses: report_extract, depends_on: [s2], inputs: {schema: aecq, docs: "s2.normalized.json"}, outputs: [reliability-trend.xlsx], checkpoint: per_device_family}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [reliability-trend.xlsx], prompt: "异常批次给同工艺批次对比；客户名称脱敏仅留项目代号"}, outputs: [trend-notes.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [reliability-trend.xlsx, trend-notes.md], outputs: [artifact_manifest]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console, note: L4 隔离预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_device_family)"
```

## 4.7 生产计划与供应链（US-333..US-336）

### US-333 ｜ 生产计划员 ｜ 多工厂多情景排产建议 ｜ data ｜ P0

```yaml
id: US-333
title: 多工厂多情景排产建议
task_type: data
domain_cell: mfg
priority: P0
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  orders_uri: {type: uri}
  capacity_uri: {type: uri}
  material_uri: {type: uri}
  horizon_days: {type: int, min: 7, max: 90, default: 30}
  scenario_set: {type: list[enum], values: [delivery_first, cost_first, balanced], default: [delivery_first, cost_first, balanced]}
  cross_bu_visible: {type: bool, default: false}
context_refs:
  - snapshot:${orders_uri}
  - snapshot:${capacity_uri}
  - snapshot:${material_uri}
  - mcp:erp#get_orders             # P1，只读
  - mcp:mes#get_capacity           # 只读
  - mcp:scm#get_material_readiness  # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [orders, capacity, materials]}
  - {id: s2, uses: production_planning, fan_out: scenario_set, depends_on: [s1], inputs: {mode: scenario, orders: "s1.orders", capacity: "s1.capacity", materials: "s1.materials", horizon: "${horizon_days}"}, outputs: [plan-scenarios.xlsx], checkpoint: per_factory}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [plan-scenarios.xlsx], prompt: "扣除维护窗产能；缺料标物料假设不完整给风险区间；跨部仅聚合"}, outputs: [plan-compare.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [plan-scenarios.xlsx, plan-compare.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-333/"}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_factory)"
```

### US-334 ｜ 生产计划员 ｜ 插单/缺料影响面快速评估 ｜ data ｜ P1

```yaml
id: US-334
title: 插单/缺料影响面快速评估
task_type: data
domain_cell: mfg
priority: P1
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  urgent_order: {type: object}
  current_schedule_ref: {type: str}
  inventory_ref: {type: str}
  supplier_eta_ref: {type: str}
  write_back: {type: bool, default: false}
context_refs:
  - mcp:erp#get_orders             # 只读
  - mcp:mes#get_schedule           # 只读
  - mcp:scm#get_eta                # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [schedule, inventory, eta]}
  - {id: s2, uses: production_planning, depends_on: [s1], inputs: {mode: insert, order: "${urgent_order}", schedule: "s1.schedule", inventory: "s1.inventory", eta: "s1.eta"}, outputs: [insert-order-impact.md], checkpoint: false}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [insert-order-impact.md], prompt: "给可插/需调/不可插与代价；关键料 ETA 晚给替代/拆单；不自动改排产"}, outputs: [impact-narrative.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [insert-order-impact.md, impact-narrative.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-334/"}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_factory)"
```

### US-335 ｜ 采购工程师 ｜ 报价归一化与比价矩阵 ｜ data ｜ P0

```yaml
id: US-335
title: 报价归一化与比价矩阵
task_type: data
domain_cell: mfg
priority: P0
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  quote_pack_uri: {type: uri}
  item_master_ref: {type: str}
  currency_base: {type: enum, default: CNY}
  tax_basis: {type: enum, values: [tax_included, tax_excluded], default: tax_included}
  anomaly_threshold: {type: float, default: 0.3}
  cross_category_visible: {type: bool, default: false}
context_refs:
  - snapshot:${quote_pack_uri}
  - mcp:srm#get_quotes             # P1，只读
  - mcp:erp#get_item_master        # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [quotes, items]}
  - {id: s2, uses: quote_normalize_compare, fan_out: items, depends_on: [s1], inputs: {quotes: "s1.quotes", items: "s1.items", currency: "${currency_base}", tax: "${tax_basis}", anomaly: "${anomaly_threshold}"}, outputs: [quote-matrix.xlsx, anomalies.json], checkpoint: per_category}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [anomalies.json], prompt: "显著低价标需成本复核而非推荐；无授权品类仅显示存在报价"}, outputs: [quote-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [quote-matrix.xlsx, anomalies.json, quote-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_category)"
```

### US-336 ｜ 采购工程师 ｜ 合同条款偏离与供应商风险扫描 ｜ review ｜ P1

```yaml
id: US-336
title: 合同条款偏离与供应商风险扫描
task_type: review
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  contract_ids: {type: list[str], len: "1..100"}
  framework_ref: {type: str}
  delivery_history_ref: {type: str}
  risk_db_ref: {type: str}
  export_control_check: {type: bool, default: true}
context_refs:
  - mcp:contract#compare          # 只读
  - mcp:srm#get_supplier          # 只读
  - mcp:riskdb#query              # 离线更新，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [contracts, framework, supplier, risk]}
  - {id: s2, uses: contract_deviation_review, fan_out: contract_ids, depends_on: [s1], inputs: {profile: supplier, contracts: "s1.contracts", framework: "s1.framework", history: "s1.supplier", risk: "s1.risk"}, outputs: [contract-risk.md], checkpoint: per_contract}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [contract-risk.md], prompt: "四类偏离；交付延迟趋势；涉出口管制物项转 EC 复核"}, outputs: [risk-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [contract-risk.md, risk-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_contract)"
```

## 4.8 质量、设备与 EHS（US-337..US-343）

### US-337 ｜ 质量工程师 ｜ PPAP 文件包完整性与一致性核对 ｜ review ｜ P0

```yaml
id: US-337
title: PPAP 文件包完整性与一致性核对
task_type: review
domain_cell: mfg
priority: P0
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  ppap_pack_uri: {type: uri}
  customer_requirements_uri: {type: uri}
  submission_level: {type: int, min: 1, max: 5, default: 3}
  internal_copy: {type: bool, default: true}
  auto_send_customer: {type: bool, default: false}
context_refs:
  - snapshot:${ppap_pack_uri}
  - snapshot:${customer_requirements_uri}
  - mcp:qms#get_ppap               # P1，只读
  - mcp:plm#get_document           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [ppap, requirements]}
  - {id: s2, uses: ppap_check, depends_on: [s1], inputs: {pack: "s1.ppap", requirements: "s1.requirements", level: "${submission_level}"}, outputs: [ppap-gaps.xlsx, signoff-status.json], checkpoint: per_file}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [ppap-gaps.xlsx], prompt: "PFMEA/CP 版本不一致标阻断；客户版脱敏内部版保原文；需质量经理签批"}, outputs: [gap-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [ppap-gaps.xlsx, signoff-status.json, gap-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: two_party, note: 质量经理签批后才可提交客户}, outputs: [approval_record]}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_file)"
```

### US-338 ｜ 质量工程师 ｜ 8D 报告草稿与相似案例复用 ｜ doc ｜ P1

```yaml
id: US-338
title: 8D 报告草稿与相似案例复用
task_type: doc
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  complaint_id: {type: str}
  batch_trace_ref: {type: str}
  historical_8d_scope: {type: enum, values: [project, bu], default: bu}
  d_stage_limit: {type: int, min: 1, max: 8, default: 4}
  close_complaint: {type: bool, default: false}
context_refs:
  - mcp:qms#get_8d                 # 只读
  - mcp:mes#query_trace            # 只读
  - mcp:srm#get_supplier           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, scope: "${historical_8d_scope}"}, outputs: [complaint, trace, history]}
  - {id: s2, uses: eight_d_draft, depends_on: [s1], inputs: {complaint: "s1.complaint", trace: "s1.trace", history: "s1.history", stage_limit: "${d_stage_limit}"}, outputs: [8d-draft.md, similar-cases.xlsx], checkpoint: per_complaint}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [8d-draft.md], prompt: "D1–D4 含围堵措施候选与证据链接；根因涉供应商标 SQE 联合评审，不判责"}, outputs: [8d-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [8d-draft.md, similar-cases.xlsx, 8d-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_complaint)"
```

### US-339 ｜ 质量工程师 ｜ SPC 异常批量复盘与产线排序 ｜ data ｜ P1

```yaml
id: US-339
title: SPC 异常批量复盘与产线排序
task_type: data
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  spc_alerts_uri: {type: uri}
  shift_data_ref: {type: str}
  week: {type: date_range}
  cluster_min_size: {type: int, default: 5}
  safety_characteristic_tags: {type: list[str], optional: true}
context_refs:
  - snapshot:${spc_alerts_uri}
  - mcp:spc#query_series           # 只读
  - mcp:mes#get_shift              # 只读
  - mcp:qms#get_incident           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [alerts, shifts]}
  - {id: s2, uses: process_statistics_review, depends_on: [s1], inputs: {mode: spc, alerts: "s1.alerts", shifts: "s1.shifts", min_size: "${cluster_min_size}"}, outputs: [spc-review.md, clusters.json], checkpoint: per_line}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [clusters.json], prompt: "Top20 簇标误报可能；班次集中给排查顺序；安全特性立即停线升级"}, outputs: [spc-review-narrative.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [spc-review.md, spc-review-narrative.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_line)"
```

### US-340 ｜ 设备工程师 ｜ 设备故障聚类与 OEE 损失分析 ｜ data ｜ P0

```yaml
id: US-340
title: 设备故障聚类与 OEE 损失分析
task_type: data
domain_cell: mfg
priority: P0
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  eam_workorders_uri: {type: uri}
  downtime_uri: {type: uri}
  iot_log_uri: {type: uri}
  oee_loss_model: {type: enum, values: [six_loss], default: six_loss}
  redact_device_keys: {type: bool, default: true}
context_refs:
  - snapshot:${eam_workorders_uri}
  - snapshot:${downtime_uri}
  - snapshot:${iot_log_uri}
  - mcp:eam#get_workorders         # P1，只读
  - mcp:iot#get_logs               # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, redact: ["device_keys"]}, outputs: [workorders, downtime, iot]}
  - {id: s2, uses: equipment_oee_analysis, fan_out: workshops, depends_on: [s1], inputs: {wo: "s1.workorders", downtime: "s1.downtime", iot: "s1.iot", loss_model: "${oee_loss_model}"}, outputs: [oee-loss.md, maintenance-priority.csv], checkpoint: per_workshop}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [oee-loss.md], prompt: "Top20 故障、MTBF/MTTR、六大损失；重复故障建议根因而非换件"}, outputs: [oee-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [oee-loss.md, maintenance-priority.csv, oee-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-340/"}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_workshop)"
```

### US-341 ｜ 设备工程师 ｜ 备件需求预测与工装寿命评估 ｜ data ｜ P1

```yaml
id: US-341
title: 备件需求预测与工装寿命评估
task_type: data
domain_cell: mfg
priority: P1
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  spare_consumption_ref: {type: str}
  inventory_ref: {type: str}
  tooling_ledger_ref: {type: str}
  horizon_months: {type: int, min: 1, max: 12, default: 3}
  auto_purchase: {type: bool, default: false}
context_refs:
  - mcp:eam#get_spares             # 只读
  - mcp:wms#get_inventory          # 只读
  - mcp:mes#get_tooling            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [consumption, inventory, tooling]}
  - {id: s2, uses: spare_forecast, fan_out: factories, depends_on: [s1], inputs: {consumption: "s1.consumption", inventory: "s1.inventory", tooling: "s1.tooling", horizon: "${horizon_months}"}, outputs: [spare-forecast.xlsx, tooling-life.md], checkpoint: per_factory}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [spare-forecast.xlsx, tooling-life.md], prompt: "高/中/低风险与建议量；工装更换窗口与停产影响；不自动下采购单"}, outputs: [forecast-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [spare-forecast.xlsx, tooling-life.md, forecast-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-341/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_factory)"
```

### US-342 ｜ EHS 工程师 ｜ 隐患分类与法规符合性扫描 ｜ review ｜ P0

```yaml
id: US-342
title: 隐患分类与法规符合性扫描
task_type: review
domain_cell: mfg
priority: P0
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  hazard_ledger_uri: {type: uri}
  regulation_db_version: {type: str}
  factory: {type: str}
  risk_matrix_ref: {type: str}
  regulation_freshness_guard: {type: bool, default: true}
context_refs:
  - snapshot:${hazard_ledger_uri}
  - mcp:reg#search                 # 法规库，只读
  - mcp:ehs#get_hazard             # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [hazards, regulations]}
  - {id: s2, uses: hazard_classification, fan_out: factories, depends_on: [s1], inputs: {hazards: "s1.hazards", regs: "s1.regulations", matrix: "${risk_matrix_ref}", freshness: "${regulation_freshness_guard}"}, outputs: [hazard-classification.xlsx], checkpoint: per_factory}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [hazard-classification.xlsx], prompt: "机械/电气/消防/危化/职业健康分类与等级；法规过期暂停结论"}, outputs: [hazard-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [hazard-classification.xlsx, hazard-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-342/"}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_factory)"
```

### US-343 ｜ EHS 工程师 ｜ 碳排核算与减排情景 ｜ data ｜ P1

```yaml
id: US-343
title: 碳排核算与减排情景
task_type: data
domain_cell: mfg
priority: P1
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  factories: {type: list[str], len: "1..10"}
  energy_ref: {type: str}
  logistics_ref: {type: str}
  procurement_ref: {type: str}
  scopes: {type: list[enum], values: [scope1, scope2, scope3], default: [scope1, scope2, scope3]}
  external_disclosure: {type: bool, default: false}
context_refs:
  - mcp:energy#query               # 只读
  - mcp:erp#get_procurement        # 只读
  - mcp:tms#get_shipment           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [energy, logistics, procurement]}
  - {id: s2, uses: carbon_accounting, fan_out: factories, depends_on: [s1], inputs: {energy: "s1.energy", logistics: "s1.logistics", procurement: "s1.procurement", scopes: "${scopes}"}, outputs: [carbon-accounting.xlsx, data-gaps.md], checkpoint: per_factory}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [carbon-accounting.xlsx, data-gaps.md], prompt: "附排放因子来源；缺计量给估算区间不伪造；披露需 EHS 与财务复核"}, outputs: [carbon-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [carbon-accounting.xlsx, data-gaps.md, carbon-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-343/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_factory)"
```

## 4.9 制造 IT、物流与工业工程（US-344..US-352）

### US-344 ｜ 制造 IT 工程师 ｜ 全链路追溯批量核对 ｜ data ｜ P0

```yaml
id: US-344
title: 全链路追溯批量核对
task_type: data
domain_cell: mfg
priority: P0
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  point_records_uri: {type: uri}
  bom_ref: {type: str}
  month: {type: date_range}
  factories: {type: list[str]}
  sample_top_n: {type: int, default: 50}
  cross_factory_scope: {type: bool, default: false}
context_refs:
  - snapshot:${point_records_uri}
  - mcp:mes#query_trace            # P1，只读
  - mcp:wms#get_inventory          # 只读
  - mcp:datalake#query             # 只读视图
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, factories: "${factories}"}, outputs: [dataset_ref, bom]}
  - {id: s2, uses: data_query, depends_on: [s1], inputs: {dataset: "s1.dataset_ref", readonly: true, ttl: ephemeral_volume}, outputs: [link_stats.json], checkpoint: per_factory}
  - {id: s3, uses: traceability_chain_check, depends_on: [s2], inputs: {stats: "s2.link_stats.json", bom: "s1.bom", sample_top_n: "${sample_top_n}"}, outputs: [trace-gaps.xlsx], checkpoint: per_factory_date}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [trace-gaps.xlsx], summary_only: true, prompt: "断链分布与 Top 样本；可疑批次给受影响 VIN 范围；越权只返回本厂"}, outputs: [trace-notes.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [trace-gaps.xlsx, trace-notes.md], outputs: [artifact_manifest], note: 任务结束临时明细卷加密擦除，仅留聚合}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_factory_date)"
```

### US-345 ｜ 制造 IT 工程师 ｜ MES 接口日志聚类与失败归因 ｜ review ｜ P1

```yaml
id: US-345
title: MES 接口日志聚类与失败归因
task_type: review
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  interface_log_uri: {type: uri}
  config_baseline_ref: {type: str}
  week: {type: date_range}
  top_errors_n: {type: int, default: 10}
  metadata_only: {type: bool, default: true}
context_refs:
  - snapshot:${interface_log_uri}
  - mcp:mes#get_interface_log      # 只读
  - mcp:monitoring#query           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, metadata_only: "${metadata_only}"}, outputs: [logs, baseline]}
  - {id: s2, uses: event_log_cluster, depends_on: [s1], inputs: {profile: interface, logs: "s1.logs", baseline: "s1.baseline", top_n: "${top_errors_n}"}, outputs: [interface-health.md, clusters.json], checkpoint: false}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [interface-health.md], prompt: "失败率/Top 错误码/受影响工厂；版本发布后上升关联发布并建议回滚核查"}, outputs: [interface-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [interface-health.md, interface-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_interface)"
```

### US-346 ｜ 制造 IT 工程师 ｜ 数据质量规则生成与巡检 ｜ data ｜ P1

```yaml
id: US-346
title: 数据质量规则生成与巡检
task_type: data
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  table_specs_uri: {type: uri}
  lake_metadata_ref: {type: str}
  rule_types: {type: list[enum], values: [completeness, uniqueness, timeliness, enum], default: [completeness, uniqueness, timeliness, enum]}
  write_production: {type: bool, default: false}
context_refs:
  - snapshot:${table_specs_uri}
  - mcp:datalake#get_metadata      # 只读
  - mcp:mes#get_tables             # 只读
  - mcp:erp#get_tables             # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [specs, metadata]}
  - {id: s2, uses: data_query, depends_on: [s1], inputs: {dataset: "s1.metadata", readonly: true, trial_run: true}, outputs: [dq_samples.json], checkpoint: per_table}
  - {id: s3, uses: data_quality_rules, depends_on: [s2], inputs: {specs: "s1.specs", samples: "s2.dq_samples.json", types: "${rule_types}"}, outputs: [dq-report.xlsx, rules.yaml], checkpoint: per_table}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [dq-report.xlsx], prompt: "空值突增定位上游接口与时间窗，给影响报表；只输出建议不写生产表"}, outputs: [dq-notes.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [dq-report.xlsx, rules.yaml, dq-notes.md], outputs: [artifact_manifest]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_table)"
```

### US-347 ｜ 物流计划员 ｜ 入厂物流与线边库存差异核对 ｜ data ｜ P0

```yaml
id: US-347
title: 入厂物流与线边库存差异核对
task_type: data
domain_cell: mfg
priority: P0
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  wms_inventory_uri: {type: uri}
  mes_consumption_uri: {type: uri}
  tms_arrival_uri: {type: uri}
  warehouses: {type: list[str]}
  auto_replenish: {type: bool, default: false}
context_refs:
  - snapshot:${wms_inventory_uri}
  - snapshot:${mes_consumption_uri}
  - snapshot:${tms_arrival_uri}
  - mcp:wms#get_inventory          # P1，只读
  - mcp:mes#get_consumption        # 只读
  - mcp:tms#get_shipment           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [inventory, consumption, arrivals]}
  - {id: s2, uses: inventory_reconcile, fan_out: warehouses, depends_on: [s1], inputs: {inv: "s1.inventory", cons: "s1.consumption", arrivals: "s1.arrivals"}, outputs: [inventory-gap.xlsx], checkpoint: per_warehouse}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [inventory-gap.xlsx], prompt: "账实差异与原因分类；低于安全库存给补货量与最晚到货；关联包装规格；不自动下单"}, outputs: [gap-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [inventory-gap.xlsx, gap-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-347/"}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_warehouse)"
```

### US-348 ｜ 物流计划员 ｜ 关务单据预检与归类建议 ｜ review ｜ P1

```yaml
id: US-348
title: 关务单据预检与归类建议
task_type: review
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  declaration_pack_uri: {type: uri}
  order_ref: {type: str}
  tms_ref: {type: str}
  destination_countries: {type: list[str]}
  export_control_check: {type: bool, default: true}
context_refs:
  - snapshot:${declaration_pack_uri}
  - mcp:customs#get_declaration    # 只读
  - mcp:erp#get_orders             # 只读
  - mcp:tms#get_shipment           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [declarations, orders, shipments]}
  - {id: s2, uses: customs_precheck, fan_out: declaration_pack, depends_on: [s1], inputs: {declarations: "s1.declarations", orders: "s1.orders", shipments: "s1.shipments", countries: "${destination_countries}"}, outputs: [customs-precheck.md], checkpoint: per_ticket}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [customs-precheck.md], prompt: "缺失字段/金额不一致/归类疑点；涉出口管制转 EC 并提示需许可证判定；原产地证缺失列时限"}, outputs: [customs-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [customs-precheck.md, customs-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_ticket)"
```

### US-349 ｜ 工业工程师 ｜ 工时分析与产线平衡 ｜ data ｜ P0

```yaml
id: US-349
title: 工时分析与产线平衡
task_type: data
domain_cell: mfg
priority: P0
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  time_study_uri: {type: uri}
  process_list_uri: {type: uri}
  lines: {type: list[str], len: "1..20"}
  takt_target: {type: float}
  stability_threshold: {type: float, default: 0.2}
context_refs:
  - snapshot:${time_study_uri}
  - snapshot:${process_list_uri}
  - mcp:mes#get_line_data          # P1，只读
  - mcp:timer#get_records          # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [time_studies, processes]}
  - {id: s2, uses: line_balance_analysis, fan_out: lines, depends_on: [s1], inputs: {times: "s1.time_studies", processes: "s1.processes", takt: "${takt_target}", stability: "${stability_threshold}"}, outputs: [line-balance.xlsx, bottleneck.md], checkpoint: per_line}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [line-balance.xlsx, bottleneck.md], prompt: "节拍/平衡率/瓶颈/人员配置；波动大标需重测给样本量；工装变更需工艺设备联合评审"}, outputs: [balance-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [line-balance.xlsx, bottleneck.md, balance-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-349/"}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_line)"
```

### US-350 ｜ 工业工程师 ｜ 布局优化与精益案例检索 ｜ review ｜ P1

```yaml
id: US-350
title: 布局优化与精益案例检索
task_type: review
domain_cell: mfg
priority: P1
clearance: L2
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  layout_cad_uri: {type: uri}
  wip_ref: {type: str}
  logistics_volume_ref: {type: str}
  case_scope: {type: str}
  fire_code_ref: {type: str}
context_refs:
  - snapshot:${layout_cad_uri}
  - mcp:cad#get_layout             # 只读
  - mcp:mes#get_wip                # 只读
  - mcp:knowledgebase#search       # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [layout, wip, logistics, cases]}
  - {id: s2, uses: layout_optimization, depends_on: [s1], inputs: {layout: "s1.layout", wip: "s1.wip", logistics: "s1.logistics", fire_code: "${fire_code_ref}"}, outputs: [layout-options.md], checkpoint: false}
  - {id: s3, uses: benchmark_matrix, depends_on: [s2], inputs: {profile: lean_case, cases: "s1.cases", scope: "${case_scope}"}, outputs: [lean-cases.xlsx]}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [layout-options.md, lean-cases.xlsx], prompt: "3 套候选含搬运距离/面积/投资；消防净宽强制校验，标不合规项"}, outputs: [layout-narrative.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [layout-options.md, lean-cases.xlsx, layout-narrative.md], outputs: [artifact_manifest]}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-350/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_layout)"
```

### US-351 ｜ 供应商质量工程师 ｜ 供应商审核报告与不符合项分级 ｜ doc ｜ P0

```yaml
id: US-351
title: 供应商审核报告与不符合项分级
task_type: doc
domain_cell: mfg
priority: P0
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  audit_records_uri: {type: uri}
  checklist_uri: {type: uri}
  evidence_photos_uri: {type: uri}
  severity_matrix_ref: {type: str}
  send_to_supplier: {type: bool, default: false}
context_refs:
  - snapshot:${audit_records_uri}
  - snapshot:${checklist_uri}
  - snapshot:${evidence_photos_uri}
  - mcp:srm#get_audit              # P1，只读
  - mcp:qms#get_ncr                # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [records, checklist, photos]}
  - {id: s2, uses: supplier_audit_report, fan_out: checklist, depends_on: [s1], inputs: {records: "s1.records", checklist: "s1.checklist", photos: "s1.photos", matrix: "${severity_matrix_ref}"}, outputs: [audit-report.md, ncr-list.xlsx], checkpoint: per_audit}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [audit-report.md, ncr-list.xlsx], prompt: "符合/轻微/重大三态与证据；安全件重大要求 48h 围堵；需 SQE 主管与采购会签"}, outputs: [audit-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [audit-report.md, ncr-list.xlsx, audit-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: two_party, note: SQE 主管与采购会签后可发供应商}, outputs: [approval_record]}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_audit)"
```

### US-352 ｜ 供应商质量工程师 ｜ 来料质量趋势与索赔证据链 ｜ data ｜ P1

```yaml
id: US-352
title: 来料质量趋势与索赔证据链
task_type: data
domain_cell: mfg
priority: P1
clearance: L3
window: mfg-lowpeak
params_schema:
  extends: CommonEnvelope
  incoming_inspection_ref: {type: str}
  line_defect_ref: {type: str}
  supplier_batch_ref: {type: str}
  months: {type: int, min: 1, max: 24, default: 6}
  claim_threshold: {type: float, default: 0.8}
context_refs:
  - mcp:qms#get_incoming           # 只读
  - mcp:mes#get_defects            # 只读
  - mcp:srm#get_supplier           # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [incoming, defects, batches]}
  - {id: s2, uses: incoming_quality_trend, fan_out: suppliers, depends_on: [s1], inputs: {incoming: "s1.incoming", defects: "s1.defects", batches: "s1.batches", months: "${months}"}, outputs: [incoming-trend.xlsx, claim-evidence.md], checkpoint: per_supplier}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [incoming-trend.xlsx, claim-evidence.md], prompt: "批次合格率趋势/Top 不良/排名；停线损失含工时与照片索引；证据不足明确不建议索赔"}, outputs: [trend-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [incoming-trend.xlsx, claim-evidence.md, trend-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_supplier)"
```

## 4.10 财务、HR 与法务（US-353..US-359）

### US-353 ｜ 成本会计师 ｜ 车型 BOM 成本拆解与工厂差异 ｜ data ｜ P0

```yaml
id: US-353
title: 车型 BOM 成本拆解与工厂差异
task_type: data
domain_cell: corp
priority: P0
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  vehicle_model: {type: str}
  bom_cost_uri: {type: uri}
  labor_rate_ref: {type: str}
  factories: {type: list[str]}
  estimate_policy: {type: enum, values: [mark_estimate], default: mark_estimate}
context_refs:
  - snapshot:${bom_cost_uri}
  - mcp:erp#get_bom_cost           # P1，只读
  - mcp:plm#get_bom                # 只读
  - mcp:mes#get_labor              # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [bom_cost, labor, factories]}
  - {id: s2, uses: cost_analysis, fan_out: factories, depends_on: [s1], inputs: {mode: breakdown, model: "${vehicle_model}", bom: "s1.bom_cost", labor: "s1.labor"}, outputs: [cost-breakdown.xlsx, plant-diff.md], checkpoint: per_model}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [cost-breakdown.xlsx, plant-diff.md], prompt: "材料/人工/制造/物流四层；工厂差异>10% 给费率/良率/运距归因；缺失标估算区间"}, outputs: [cost-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [cost-breakdown.xlsx, plant-diff.md, cost-notes.md], outputs: [artifact_manifest], note: 含供应商价格，仅项目组可见，下载水印+审计}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: two_party}, outputs: [approval_record]}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed, task.preempted], channels: [im, inapp]}
checkpoint: "step-level(per_model)"
```

### US-354 ｜ 成本会计师 ｜ 降本机会挖掘与 should-cost 对比 ｜ data ｜ P1

```yaml
id: US-354
title: 降本机会挖掘与 should-cost 对比
task_type: data
domain_cell: corp
priority: P1
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  historical_models: {type: list[str]}
  current_bom_ref: {type: str}
  quote_ref: {type: str}
  should_cost_model_ref: {type: str}
  top_n: {type: int, default: 30}
context_refs:
  - mcp:erp#get_bom_cost           # 只读
  - mcp:srm#get_quotes             # 只读
  - mcp:plm#get_change             # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [history, bom, quotes]}
  - {id: s2, uses: cost_analysis, fan_out: historical_models, depends_on: [s1], inputs: {mode: reduction, history: "s1.history", bom: "s1.bom", quotes: "s1.quotes", should_cost: "${should_cost_model_ref}", top_n: "${top_n}"}, outputs: [cost-reduction.xlsx], checkpoint: per_model}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [cost-reduction.xlsx], prompt: "Top30 降本含金额/难度/责任部门；报价高于 should-cost 给材料/工艺/利润拆解；设计变更需研发质量评审"}, outputs: [reduction-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [cost-reduction.xlsx, reduction-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_model)"
```

### US-355 ｜ 财务 BP ｜ 年度预算与滚动预测多情景 ｜ data ｜ P0

```yaml
id: US-355
title: 年度预算与滚动预测多情景
task_type: data
domain_cell: corp
priority: P0
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  assumptions_uri: {type: uri}
  erp_actual_ref: {type: str}
  scenarios: {type: list[enum], values: [base, optimistic, pessimistic], default: [base, optimistic, pessimistic]}
  horizon_months: {type: int, default: 12}
  month_end_guard: {type: bool, default: true}
context_refs:
  - snapshot:${assumptions_uri}
  - mcp:erp#get_actuals            # P1，只读
  - mcp:bi#get_metric              # 只读
  - mcp:budget#get_plan            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, month_end_guard: "${month_end_guard}"}, outputs: [assumptions, actuals]}
  - {id: s2, uses: fpna_analysis, fan_out: scenarios, depends_on: [s1], inputs: {mode: scenario, assumptions: "s1.assumptions", actuals: "s1.actuals", horizon: "${horizon_months}"}, outputs: [budget-scenarios.xlsx], checkpoint: per_scenario}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [budget-scenarios.xlsx], prompt: "基准/乐观/悲观收入毛利费用现金流；假设不一致列差异不静默覆盖；标机密-预算"}, outputs: [scenario-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [budget-scenarios.xlsx, scenario-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_scenario)"
```

### US-356 ｜ 财务 BP ｜ 月度经营分析预实差异归因 ｜ data ｜ P1

```yaml
id: US-356
title: 月度经营分析预实差异归因
task_type: data
domain_cell: corp
priority: P1
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  bu_id: {type: str}
  period: {type: str, note: YYYY-MM}
  erp_actual_ref: {type: str}
  budget_ref: {type: str}
  volume_ref: {type: str}
  require_closed_period: {type: bool, default: true}
context_refs:
  - mcp:erp#get_actuals            # 只读
  - mcp:bi#get_metric              # 只读
  - mcp:budget#get_plan            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, require_closed: "${require_closed_period}"}, outputs: [actuals, budget, volume]}
  - {id: s2, uses: fpna_analysis, depends_on: [s1], inputs: {mode: variance, bu: "${bu_id}", period: "${period}", actuals: "s1.actuals", budget: "s1.budget", volume: "s1.volume"}, outputs: [monthly-analysis.md, variance.xlsx], checkpoint: per_report}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [monthly-analysis.md, variance.xlsx], prompt: "收入/成本/费用/现金流拆分；量价费归因；无法解释标待业务确认；未关账拒绝结论"}, outputs: [variance-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [monthly-analysis.md, variance.xlsx, variance-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_report)"
```

### US-357 ｜ HR 招聘 ｜ 简历批量初筛与岗位匹配摘要 ｜ doc ｜ P0

```yaml
id: US-357
title: 简历批量初筛与岗位匹配摘要
task_type: doc
domain_cell: corp
priority: P0
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  resume_pack_uri: {type: uri}
  job_requirements_ref: {type: str}
  positions: {type: list[str]}
  anonymize_level: {type: enum, values: [code_id], default: code_id}
  human_confirm: {type: bool, default: true}
context_refs:
  - snapshot:${resume_pack_uri}
  - mcp:hr#get_jobs                # P1，只读
  - mcp:ats#get_positions          # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, anonymize: "${anonymize_level}"}, outputs: [resumes, jobs]}
  - {id: s2, uses: resume_screen, fan_out: positions, depends_on: [s1], inputs: {resumes: "s1.resumes", jobs: "s1.jobs", human_confirm: "${human_confirm}"}, outputs: [shortlist.xlsx, match-reasons.json], checkpoint: per_position}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [match-reasons.json], prompt: "只提供排序建议，最终约面人工确认并记录 override；信息不足不直接淘汰"}, outputs: [screen-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [shortlist.xlsx, screen-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_position)"
```

### US-358 ｜ HR 薪酬 ｜ 薪酬带宽与调薪测算底稿 ｜ data ｜ P1

```yaml
id: US-358
title: 薪酬带宽与调薪测算底稿
task_type: data
domain_cell: corp
priority: P1
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  comp_data_scope: {type: str}
  grades: {type: list[str]}
  regions: {type: list[str]}
  market_benchmark_ref: {type: str}
  k_anonymity_min: {type: int, min: 5, default: 5}
  output_individual_detail: {type: bool, default: false}
context_refs:
  - mcp:hr#get_comp_band           # 只读，工号化
  - mcp:erp#get_cost_center        # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, pseudonymize: true, isolated_tenant: true}, outputs: [comp, benchmark]}
  - {id: s2, uses: comp_band_analysis, fan_out: grades, depends_on: [s1], inputs: {comp: "s1.comp", benchmark: "s1.benchmark", regions: "${regions}", k_min: "${k_anonymity_min}"}, outputs: [comp-band.xlsx, anomaly.json], checkpoint: per_bu}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [comp-band.xlsx], summary_only: true, prompt: "只输出聚合与脱敏分位；倒挂给人数与岗位不输出姓名；样本<5 拒绝输出"}, outputs: [comp-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [comp-band.xlsx, comp-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console, note: 仅聚合，工号化，禁止个人明细导出}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_bu)"
```

### US-359 ｜ 法务 ｜ 合同条款比对与偏离清单 ｜ review ｜ P0

```yaml
id: US-359
title: 合同条款比对与偏离清单
task_type: review
domain_cell: corp
priority: P0
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  contract_uri: {type: uri}
  template_ref: {type: str}
  clause_categories: {type: list[enum], values: [payment, warranty, liability, ip, dispute], default: [payment, warranty, liability, ip, dispute]}
  cross_border_check: {type: bool, default: true}
  generate_external_letter: {type: bool, default: false}
context_refs:
  - snapshot:${contract_uri}
  - mcp:contract#compare           # P1，只读
  - mcp:legal#get_template         # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [contract, template]}
  - {id: s2, uses: contract_deviation_review, depends_on: [s1], inputs: {profile: legal, contract: "s1.contract", template: "s1.template", categories: "${clause_categories}"}, outputs: [contract-deviation.xlsx], checkpoint: per_contract}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [contract-deviation.xlsx], prompt: "五类偏离；删除责任上限标高危并引模板；跨境数据/出口管制转法务与 EC；需律师确认不自动生成对外函件"}, outputs: [deviation-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [contract-deviation.xlsx, deviation-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: two_party, note: 法务律师确认}, outputs: [approval_record]}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_contract)"
```

## 4.11 出口管制、信息安全与审计（US-360..US-363）

### US-360 ｜ 出口管制专员 ｜ 物项分类与制裁名单筛查 ｜ review ｜ P1

```yaml
id: US-360
title: 物项分类与制裁名单筛查
task_type: review
domain_cell: corp
priority: P1
clearance: L4
window: corp-window
params_schema:
  extends: CommonEnvelope
  item_ids: {type: list[str], len: "1..500"}
  destination_countries: {type: list[str]}
  end_user_ref: {type: str}
  sanctions_list_version: {type: str}
  block_on_hit: {type: bool, default: true}
context_refs:
  - mcp:ec#classify                # 出口管制库，绝密
  - mcp:ec#screen_party            # 制裁名单，离线更新
  - mcp:erp#get_item               # 只读
  - mcp:plm#get_item               # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, no_egress: true, isolated_tenant: true}, outputs: [items, parties]}
  - {id: s2, uses: export_control_review, fan_out: item_ids, depends_on: [s1], inputs: {mode: classify, items: "s1.items", countries: "${destination_countries}", end_user: "s1.parties", list_version: "${sanctions_list_version}"}, outputs: [ec-screening.xlsx], checkpoint: per_item}
  - {id: s3, uses: approval_gate, depends_on: [s2], inputs: {policy: dual_control, note: 命中制裁名单立即阻断并告警}, outputs: [block_or_pass]}
  - {id: s4, uses: llm_infer, depends_on: [s3], inputs: {inputs: [ec-screening.xlsx], prompt: "ECCN/管制清单候选与依据；证据不足标需技术专家判定；绝密不导出"}, outputs: [ec-notes.md]}
  - {id: s5, uses: artifact_collect, depends_on: [s4], inputs: [ec-screening.xlsx, ec-notes.md], outputs: [artifact_manifest], note: L4 不可导出，仅受控终端}
  - {id: s6, uses: notify, depends_on: [s5], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console, note: L4 受控终端预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_item)"
```

### US-361 ｜ 出口管制专员 ｜ 技术出口判定与海外工厂数据合规 ｜ review ｜ P2

```yaml
id: US-361
title: 技术出口判定与海外工厂数据合规
task_type: review
domain_cell: corp
priority: P2
clearance: L4
window: corp-window
params_schema:
  extends: CommonEnvelope
  overseas_positions: {type: list[str]}
  system_permissions_ref: {type: str}
  data_types: {type: list[str]}
  countries: {type: list[str]}
  deem_export_rule_ref: {type: str}
context_refs:
  - mcp:iam#get_permissions        # 只读
  - mcp:hr#get_employee_anonymized # 只读
  - mcp:plm#get_document           # 只读
  - mcp:ec#classify                # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, isolated_tenant: true}, outputs: [positions, permissions, ec_policy]}
  - {id: s2, uses: export_control_review, fan_out: countries, depends_on: [s1], inputs: {mode: deemed, positions: "s1.positions", permissions: "s1.permissions", data_types: "${data_types}", rule: "${deem_export_rule_ref}"}, outputs: [deemed-export.md], checkpoint: per_country_position}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [deemed-export.md], prompt: "可访问/需许可/禁止三态及依据；视同出口要求许可或本地化；脱敏可反推不放行"}, outputs: [deemed-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [deemed-export.md, deemed-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: approval_gate, depends_on: [s4], inputs: {policy: four_eyes}, outputs: [approval_record]}
distribution:
  - {kind: console, note: L4 受控预览}
notification: {events: [task.succeeded, task.failed], channels: [inapp, email]}
checkpoint: "step-level(per_country_position)"
```

### US-362 ｜ 信息安全工程师 ｜ SIEM 告警聚类与处置建议 ｜ review ｜ P1

```yaml
id: US-362
title: SIEM 告警聚类与处置建议
task_type: review
domain_cell: corp
priority: P1
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  siem_alerts_uri: {type: uri}
  attack_mapping: {type: bool, default: true}
  pentest_window_ref: {type: str}
  top_n: {type: int, default: 20}
  auto_block: {type: bool, default: false}
context_refs:
  - snapshot:${siem_alerts_uri}
  - mcp:siem#get_alerts            # 只读，摘要不含原始流量
  - mcp:iam#get_accounts           # 只读
  - mcp:cmdb#get_assets            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [alerts, pentest]}
  - {id: s2, uses: event_log_cluster, depends_on: [s1], inputs: {profile: siem, alerts: "s1.alerts", pentest: "s1.pentest", top_n: "${top_n}", attack_map: "${attack_mapping}"}, outputs: [soc-triage.md, clusters.json], checkpoint: per_event}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [clusters.json], prompt: "Top20 事件簇标 ATT&CK；与授权渗透重合降级；封禁仅给建议不改防火墙"}, outputs: [soc-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [soc-triage.md, soc-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_event)"
```

### US-363 ｜ 信息安全工程师 ｜ 权限最小化与数据分类分级审计 ｜ review ｜ P2

```yaml
id: US-363
title: 权限最小化与数据分类分级审计
task_type: review
domain_cell: corp
priority: P2
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  iam_scope: {type: str}
  cmdb_ref: {type: str}
  dlp_labels_ref: {type: str}
  systems: {type: list[str]}
  auto_revoke: {type: bool, default: false}
context_refs:
  - mcp:iam#get_policies           # 只读
  - mcp:cmdb#get_assets            # 只读
  - mcp:dlp#get_labels             # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [policies, assets, labels]}
  - {id: s2, uses: permission_audit, fan_out: systems, depends_on: [s1], inputs: {policies: "s1.policies", assets: "s1.assets", labels: "s1.labels"}, outputs: [permission-audit.xlsx], checkpoint: per_system}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [permission-audit.xlsx], prompt: "过度授权/长期未用/离职未回收；无标签机密目录标未分类高风险；回收仅生成工单草稿"}, outputs: [audit-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [permission-audit.xlsx, audit-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_system)"
```

## 4.12 PMO、产品、内审与知识管理（US-364..US-369）

### US-364 ｜ PMO ｜ 车型项目里程碑风险扫描 ｜ review ｜ P0

```yaml
id: US-364
title: 车型项目里程碑风险扫描
task_type: review
domain_cell: corp
priority: P0
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  project_portfolio_uri: {type: uri}
  gate_model: {type: enum, values: [G0-G8], default: G0-G8}
  dependency_ref: {type: str}
  top_n: {type: int, default: 20}
  cross_bu_view: {type: enum, values: [own_bu, group_aggregate], default: own_bu}
context_refs:
  - snapshot:${project_portfolio_uri}
  - mcp:pmo#get_milestones         # P1，只读
  - mcp:plm#get_deliverables       # 只读
  - mcp:qms#get_issues             # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, view: "${cross_bu_view}"}, outputs: [projects, dependencies]}
  - {id: s2, uses: pmo_reporting, fan_out: projects, depends_on: [s1], inputs: {mode: risk, projects: "s1.projects", deps: "s1.dependencies", gate_model: "${gate_model}", top_n: "${top_n}"}, outputs: [program-risk.xlsx], checkpoint: per_project}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [program-risk.xlsx], prompt: "进度偏差/逾期交付物/依赖阻塞；关键路径延迟>5 天标高危并给追赶建议；跨部仅聚合"}, outputs: [risk-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [program-risk.xlsx, risk-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
checkpoint: "step-level(per_project)"
```

### US-365 ｜ PMO ｜ 项目周报与 Gate 材料自动汇总 ｜ doc ｜ P1

```yaml
id: US-365
title: 项目周报与 Gate 材料自动汇总
task_type: doc
domain_cell: corp
priority: P1
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  project_weekly_reports_uri: {type: uri}
  qms_ref: {type: str}
  plm_ref: {type: str}
  bu_id: {type: str}
  report_period: {type: str}
  auto_submit: {type: bool, default: false}
context_refs:
  - snapshot:${project_weekly_reports_uri}
  - mcp:pmo#get_milestones         # 只读
  - mcp:qms#get_issues             # 只读
  - mcp:plm#get_deliverables       # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [weekly, qms, plm]}
  - {id: s2, uses: pmo_reporting, fan_out: projects, depends_on: [s1], inputs: {mode: weekly, weekly: "s1.weekly", qms: "s1.qms", plm: "s1.plm", bu: "${bu_id}", period: "${report_period}"}, outputs: [weekly-report.pptx, gate-pack.md], checkpoint: per_project}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [gate-pack.md], prompt: "统一口径进度/质量/成本/风险四页；完成定义不同按集团口径重算并标差异；需项目经理确认"}, outputs: [report-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [weekly-report.pptx, gate-pack.md, report-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_project)"
```

### US-366 ｜ 产品经理 ｜ 竞品对标与配置组合分析 ｜ review ｜ P0

```yaml
id: US-366
title: 竞品对标与配置组合分析
task_type: review
domain_cell: corp
priority: P0
clearance: L2
window: corp-window
params_schema:
  extends: CommonEnvelope
  competitor_materials_uri: {type: uri}
  internal_config_ref: {type: str}
  dimensions: {type: list[enum], values: [power, range, adas, cockpit, price]}
  cost_impact: {type: bool, default: true}
  source_confidence_required: {type: bool, default: true}
context_refs:
  - snapshot:${competitor_materials_uri}   # 人工下载后上传，平台不访问公网
  - mcp:market#query               # 只读
  - mcp:plm#get_config             # 只读
  - mcp:bi#get_metric              # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [competitors, internal]}
  - {id: s2, uses: benchmark_matrix, depends_on: [s1], inputs: {profile: product, competitors: "s1.competitors", internal: "s1.internal", dimensions: "${dimensions}"}, outputs: [benchmark.xlsx, config-options.json]}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [benchmark.xlsx, config-options.json], prompt: "五维矩阵；来源不可靠标置信度不纳入主结论；配置涉成本附区间需财务 BP 复核"}, outputs: [benchmark-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [benchmark.xlsx, benchmark-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-366/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_competitor)"
```

### US-367 ｜ 内审 ｜ 招投标与采购抽样核对 ｜ review ｜ P1

```yaml
id: US-367
title: 招投标与采购抽样核对
task_type: review
domain_cell: corp
priority: P1
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  procurement_packages_uri: {type: uri}
  tender_ref: {type: str}
  business_registry_ref: {type: str}
  sample_rate: {type: float, min: 0, max: 1, default: 0.1}
  conclusion_level: {type: enum, values: [lead_only], default: lead_only}
context_refs:
  - snapshot:${procurement_packages_uri}
  - mcp:erp#get_procurement        # 只读
  - mcp:srm#get_tender             # 只读
  - mcp:registry#get_company       # 工商信息，只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [packages, tenders, registry]}
  - {id: s2, uses: audit_sampling, fan_out: packages, depends_on: [s1], inputs: {packages: "s1.packages", tenders: "s1.tenders", registry: "s1.registry", rate: "${sample_rate}"}, outputs: [audit-leads.xlsx], checkpoint: per_package}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [audit-leads.xlsx], prompt: "围标/串标风险特征；关联方标高风险附股权/人员证据；线索非结论需审计师核实"}, outputs: [audit-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [audit-leads.xlsx, audit-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_package)"
```

### US-368 ｜ 内审 ｜ 费用报销凭证匹配与异常检测 ｜ data ｜ P2

```yaml
id: US-368
title: 费用报销凭证匹配与异常检测
task_type: data
domain_cell: corp
priority: P2
clearance: L3
window: corp-window
params_schema:
  extends: CommonEnvelope
  expense_records_uri: {type: uri}
  invoice_ref: {type: str}
  approval_flow_ref: {type: str}
  period: {type: str}
  pseudonymize_employee: {type: bool, default: true}
context_refs:
  - snapshot:${expense_records_uri}
  - mcp:expense#get_records        # 只读
  - mcp:erp#get_vouchers           # 只读
  - mcp:oa#get_approval            # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs, pseudonymize: "${pseudonymize_employee}"}, outputs: [expenses, invoices, approvals]}
  - {id: s2, uses: expense_anomaly, depends_on: [s1], inputs: {expenses: "s1.expenses", invoices: "s1.invoices", approvals: "s1.approvals", period: "${period}"}, outputs: [expense-anomaly.xlsx], checkpoint: per_period}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [expense-anomaly.xlsx], prompt: "重复发票/超标/拆分三类及金额；缺票标证据缺失；工号化展示仅审计组可见"}, outputs: [anomaly-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [expense-anomaly.xlsx, anomaly-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, enabled: false}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_period)"
```

### US-369 ｜ 知识管理 ｜ 标准/术语一致性与经验抽取 ｜ doc ｜ P0

```yaml
id: US-369
title: 标准/术语一致性与经验抽取
task_type: doc
domain_cell: corp
priority: P0
clearance: L1
window: corp-window
params_schema:
  extends: CommonEnvelope
  standards_uri: {type: uri}
  glossary_uri: {type: uri}
  domain_scope: {type: list[str]}
  duplicate_threshold: {type: float, min: 0, max: 1, default: 0.85}
  auto_merge: {type: bool, default: false}
context_refs:
  - snapshot:${standards_uri}
  - snapshot:${glossary_uri}
  - mcp:knowledgebase#search       # P1，只读
  - mcp:standard#get_document      # 只读
steps:
  - {id: s1, uses: fetch_context, depends_on: [], inputs: {refs: context_refs}, outputs: [standards, glossary]}
  - {id: s2, uses: standard_terminology_check, fan_out: domain_scope, depends_on: [s1], inputs: {standards: "s1.standards", glossary: "s1.glossary", threshold: "${duplicate_threshold}"}, outputs: [terminology-issues.xlsx, duplicate-cases.md], checkpoint: per_domain}
  - {id: s3, uses: llm_infer, depends_on: [s2], inputs: {inputs: [terminology-issues.xlsx, duplicate-cases.md], prompt: "同义异名/一名多义/版本冲突；跨部经验附来源与适用范围，不直接合并"}, outputs: [consistency-notes.md]}
  - {id: s4, uses: artifact_collect, depends_on: [s3], inputs: [terminology-issues.xlsx, duplicate-cases.md, consistency-notes.md], outputs: [artifact_manifest]}
  - {id: s5, uses: notify, depends_on: [s4], inputs: {event: task.succeeded}, outputs: []}
distribution:
  - {kind: console}
  - {kind: file_sync, path_prefix: "u/${owner_uid}/US-369/"}
notification: {events: [task.succeeded, task.failed], channels: [inapp]}
checkpoint: "step-level(per_domain)"
```

---

# 二、共性抽象（供引擎共享实现）

## 2.1 共性步骤库（12 个，全部 DAG 引用）

| 步骤 | 语义 | 输入 | 输出 | 关键约束 |
|---|---|---|---|---|
| `fetch_context` | 解析 `context_refs`：MCP 工具经 mcp-gateway 以 JIT 用户令牌只读拉取；快照经对象存储挂载 | refs | 统一 `ctx.*` 句柄 | 只读；无公网；标签继承；失败 fail-closed |
| `git_clone` | JIT scoped 短令牌 clone 只读仓 | repo/ref | workdir | 令牌 TTL≤任务；repo/branch∈scope |
| `git_push` | distributor 服务端代理 push/建 MR | patch/workdir | commit_sha/mr_url | 非快进走 MR，绝不 force-push |
| `mcp_call` | 单次参数化只读工具调用（行数/字段裁剪） | tool/params | rows/labels | schema 校验、审计、tool_uid 钉住 |
| `llm_infer` | 经 model-gateway 域内推理 | 摘要/标签/片段 | 文本/结构 | 绝密不落 prompt/response，只留元数据 |
| `code_run` | gVisor 沙箱执行白名单命令/脚本 | image/cmd/workdir | stdout/files | 无凭据、无外联、只读根、退出码约定 |
| `doc_transform` | B12 集群内解析/转换/OCR | docs/target | structured_json | 无外网、禁宏、病毒扫描、不持久原文 |
| `data_query` | 只读副本 SQL/统计，制造域本地节点 | dataset/sql/ttl | aggregates | 只读校验、行数上限、临时卷加密擦除 |
| `file_sync` | 用户文件空间同步（uid 前缀隔离） | artifacts/prefix | file_uri | 仅 L1/L2；路径必含 owner 前缀 |
| `notify` | 按 uid 多渠道通知 | event/payload | - | 只发 owner 本人；webhook 白名单 |
| `approval_gate` | 人工签批/双人四眼/三方会签 | policy | approval_record | 记录进哈希链审计；拒绝即终止 |
| `artifact_collect` | 产物落 S3、嵌 task_id/owner/label/水印 | artifacts | artifact_manifest | 标签随产物继承；L4 不可导出 |

## 2.2 共性步骤模式（8 类 DAG 骨架）

| 模式 | 骨架 | 覆盖故事（示例） |
|---|---|---|
| P1 快照评估 | `fetch_context → <domain>(fan_out) → llm_infer → artifact_collect` | 301、303、305、307、321、337、349 |
| P2 只读上下文报告 | `fetch_context → mcp_call×N → <domain> → artifact_collect` | 302、306、317、322、345、352 |
| P3 文档结构化抽取 | `fetch_context → doc_transform(fan_out) → report_extract → llm_infer → artifact_collect` | 312、332、326 |
| P4 差异/一致性比对 | `fetch_context(双源) → <domain diff> → llm_infer → artifact_collect` | 309、328、336、359、369 |
| P5 聚类归因 | `fetch_context(边缘脱敏) → event_log_cluster → llm_infer → artifact_collect` | 304、313、345、362 |
| P6 批量统计（模型只看聚合） | `fetch_context → data_query → <domain stats> → llm_infer(summary_only)` | 311、339、344、346、358 |
| P7 草稿生成+签批 | `<domain draft> → llm_infer → artifact_collect → approval_gate → notify` | 318、323、324、351、359 |
| P8 多情景测算 | `fetch_context → data_query×N → <domain simulate>(fan_out) → llm_infer → artifact_collect` | 333、355、353、354 |

> 上述 8 类覆盖全部 69 条；引擎只需实现 12 个通用步骤 + 55 个 domain handler，DAG 由 WorkflowDef 声明驱动。

## 2.3 共性上下文模式（context_refs）

| 上下文模式 | 连接器（目录 ID） | 典型故事 |
|---|---|---|
| 代码/需求/测试 | A01 GitLab、A05 CI、ALM、测试管理 | 301–304、314 |
| PLM/ECN/BOM/图纸 | PLM、BOM、知识库 | 305–310、326–328 |
| 制造过程 | MES、SPC、QMS、数据湖 | 311、339、344–346 |
| 试验/标定/仿真 | 试验数据、标定库、仿真数据管理 | 312–316、319–322 |
| 专利/法律 | 内部专利库、合同库、法规库 | 323–325、336、359 |
| 采购/物流/设备 | SRM/SCM、WMS/TMS、EAM、关务 | 333–335、340–341、347–348 |
| 质量/安全 | QMS、EHS、法规库、出口管制库 | 337–338、342、360–361 |
| 财务/HR | ERP、BI、预算、HR（工号化） | 353–358 |
| 安全/审计 | SIEM、IAM、CMDB、DLP、审计系统 | 362–363、367–368 |
| 知识/标准 | 知识库、标准库、术语库 | 308、350、365、369 |

## 2.4 共性分发模式（distribution）

| 分发模式 | 适用 | 规则 |
|---|---|---|
| `console` | 全部 | 产物落域内对象存储，控制台预览；L3/L4 带水印与审计 |
| `file_sync` | L1/L2 | 路径前缀 `u/<uid>/<US>/`；L3 默认关闭，例外需数据 Owner；L4 禁用 |
| `git_push` | 代码类（301/314 可选） | distributor 服务端执行；建 MR 不直推主干 |
| `webhook` | 跨系统告警 | 白名单；SSRF 防护；只发派生摘要 |

## 2.5 共性安全不变量（引擎强制）

1. 凭据查找键取**不可变任务记录** `owner_uid`，与请求方声明无关（01a §13.4）。
2. `clearance` 与 `data_labels` 在提交、挂载、工具调用、产物落盘四处校验，缺标签按机密 fail-closed。
3. 绝密（L4）任务：模型只接统计/脱敏摘要；prompt/response 不落常规日志；产物禁导出。
4. 所有 handler 不写回业务系统；写回为独立 P2 草稿能力，须 `approval_gate` 后经 distributor/网关执行。
5. `approval_gate` 策略：L3 至少两方（提交人 + 数据 Owner/域管理员）；L4 双人四眼。
6. 每个步骤边界支持 checkpoint；抢占退出码 75，恢复不耗重试预算。

---

# 三、领域专属 Handler 清单（去重后 55 个）

> 约定：输入/输出均为步骤级契约；实现要点聚焦算法与安全约束；`覆盖 US` 列出复用同一 handler 的故事。
> 所有 handler 继承 `Handler` 协议（01a §11），`params_model` 用 Pydantic frozen + `extra=forbid`。

| # | Handler | 输入 | 输出 | 实现要点 | 覆盖 US |
|---|---|---|---|---|---|
| 1 | `misra_check_patch` | workdir, branches, rule_sets, image | report.json, coverage.json, fix.patch | 分支/模块并行；MISRA/CERT/内部规范；按 Blocker/Critical/Major 分级；仅生成 patch 不推送；工具链不兼容单分支 FAIL 不拖累其余 | 301 |
| 2 | `traceability_matrix` | req, code/design, test/evidence, standard | matrix.xlsx, gaps.md | 三元关系；需求→实现→测试三态；`standard=aspice` 判孤立/无法归属，`iso26262` 判四态并引条款；不臆造关联 | 302、317 |
| 3 | `branch_diff_matrix` | workdir, baseline, dimensions, mode | impact-matrix.csv, summary.json | 接口签名/资源键/配置项结构化 diff；语义 diff 忽略注释；车控指令标 FUSA 复核 | 303 |
| 4 | `event_log_cluster` | profile, logs, aux, params | clusters.json, samples/摘要 | 统一 归一化→特征→聚类→排序；`ota/road_hil/interface/siem` 四 profile；边缘哈希 VIN、位置泛化 | 304、313、345、362 |
| 5 | `component_alternate_check` | bom, candidates, certs, dims | alternate-report.xlsx | 电气/封装/温度/认证/生命周期多维；缺 AEC-Q 直接判不可替代；安全电路标 FUSA/EMC | 305 |
| 6 | `design_checklist_review` | netlist, derating, emc | design-review.md, checklist.json | 逐器件降额余量、热设计、EMC 清单三态；精确位号与条款；仅供评审 | 306 |
| 7 | `ecn_impact_analysis` | mode(bom\|manual), ecn, bom/manual, drawings | impact.xlsx / manual-diff.md | 零件号主键建 ECN→零件→父级→工装→工厂；区分文档/实物变更；跨车型列示不合并权限 | 307、326 |
| 8 | `dmu_interference_summary` | dmu, top_n | interference-summary.md | 按严重度/总成聚合 Top N；给排查顺序；不运行 CAD | 308 |
| 9 | `process_doc_consistency` | pfmea, cp, wi, version_guard | consistency-gaps.xlsx | 工序号/特性号/控制方法三文件对齐；新增项精确到应插入行；版本不一致优先阻断 | 309 |
| 10 | `pfmea_draft` | history_8d, history_pfmea, kb, min_conf | pfmea-draft.xlsx | 按工序/失效机理聚类；每条附来源与置信度；S/O/D 建议标待确认；跨部只引脱敏统计 | 310 |
| 11 | `process_statistics_review` | mode(window\|spc), stats/alerts, params | parameter-window.md / spc-review.md | P5/P50/P95、CPK、漂移；SPC 按产线/参数/班次聚合；安全特性立即停线升级；只读聚合 | 311、339 |
| 12 | `report_extract` | schema(dvpv\|aecq), docs | summary.xlsx, per-report.json | 条件/结果/判定抽取；保留复测结论与时间顺序；受限页标记；失败项单列原因 | 312、332 |
| 13 | `testcase_draft` | req, diff, level, n, asil | testcases.md, coverage-map.csv | 每需求≥2 正向+1 异常；标注覆盖代码位置；重构无行为标低增量；ASIL 提示评审 | 314 |
| 14 | `map_diff_report` | diff, a2l, thresholds | cal-diff.md, diff.csv, stats.json | 隔离节点解析；原始 MAP 不落持久盘；按模块变化量/最大幅度/工况；超阈值标台架复核 | 315 |
| 15 | `condition_slice_report` | session, events, version, stats | cal-report.md, slice-index.json | 事件触发切片（急加速/爬坡/热管理）；版本+时间窗对齐；无权仅返回存在但受限 | 316 |
| 16 | `hara_draft` | arch, hara, incidents | hara-candidates.xlsx, safety-case-draft.md | 每功能≥3 候选场景与 S/E/C 初评；复用附来源与差异；不写入 ALM | 318 |
| 17 | `nvh_report_gen` | data, template, bands | nvh-report.pptx, issues.csv | 按测点/工况/频段生成频谱与结论；缺背景噪声标不完整跳过；聚类含传递路径 | 319 |
| 18 | `benchmark_matrix` | profile(nvh\|product\|lightweight\|lean), competitors/cases, dims | benchmark.xlsx / case-reuse.xlsx | 多维对标与分位；来源合规过滤；跨部受限案例只显示数量；不写目标书 | 320、366、308、350 |
| 19 | `cae_postprocess` | files, baseline, type, metrics | cae-report.pptx, metrics.json | 解析求解器输出（不运行求解器）；侵入量/加速度/能量曲线与基线对比；损坏即 FAIL 不出部分结论 | 321 |
| 20 | `model_quality_check` | models, matlib, categories | model-check.md | 网格质量/材料缺失/边界异常；参数名与库值精确对比；阻断问题建议禁提交求解 | 322 |
| 21 | `patent_disclosure_draft` | scheme, patents, top_k, sections | disclosure-draft.md, prior-art.xlsx | 仅域内检索；技术问题/方案/实施例/权利要求四段；相似/差异/规避；绝密零记录 | 323 |
| 22 | `oa_response_draft` | oa, app, comparison, amend_scope | oa-response-draft.md, claim-amendments.md | 逐条答复策略与证据段落；修改前后对照禁超范围；跨部只引公开著录项 | 324 |
| 23 | `fto_analysis` | features, patents, markets, legal | fto-report.xlsx, risk-memo.md | 技术特征↔权利要求对应与风险分级；过期/失效不计高危；需律师复核 | 325 |
| 24 | `multilingual_draft` | source, glossary, template | drafts/, terminology-issues.csv | 8 语草稿；未知术语保留原文待确认；安全警告必须匹配受控模板；不自动发布 | 327 |
| 25 | `bom_consistency_check` | bom, catalog, drawings | bom-spare-gap.xlsx | 缺失/冗余/位号不一致三类；停产替代表生效车型；安全件标售后确认 | 328 |
| 26 | `experiment_data_clean` | raw, metrics, no_interp | formula-compare.xlsx, quality-flags.json | 清洗+对齐配方与性能；缺关键工艺参数标不可比不插值；模型见统计不见配方原文 | 329 |
| 27 | `fa_report_gen` | records, min_rc | fa-report.md, root-cause-candidates.csv | 多源聚合时间线；每样本≥3 根因候选；涉工艺附工序窗口；安全失效标三方评审 | 330 |
| 28 | `drc_dft_triage` | drc, vectors, waivers, top_n | drc-triage.md, vector-review.csv | 按规则/区域/严重度聚合 Top30；waiver 归已豁免；不接收 GDS/不生成网表 | 331 |
| 29 | `production_planning` | mode(scenario\|insert), orders/schedule, capacity, materials | plan-scenarios.xlsx / insert-impact.md | 多情景排产与插单影响；扣维护窗产能；缺料给风险区间；跨部仅聚合；不改排产 | 333、334 |
| 30 | `quote_normalize_compare` | quotes, items, currency, tax, anomaly | quote-matrix.xlsx, anomalies.json | 统一含税人民币口径保留原值；料号/规格/MOQ/账期对齐；异常标成本复核；越权不显价 | 335 |
| 31 | `contract_deviation_review` | profile(supplier\|legal), contract, template/framework, history | contract-risk.md / contract-deviation.xlsx | 付款/质保/违约/IP/争议五类偏离；引模板条款；涉出口管制转 EC；需律师确认 | 336、359 |
| 32 | `ppap_check` | pack, requirements, level | ppap-gaps.xlsx, signoff-status.json | 18 类文件齐全/缺失/过期/未签署四态；PFMEA/CP 版本不一致阻断；客户版脱敏 | 337 |
| 33 | `eight_d_draft` | complaint, trace, history, stage_limit | 8d-draft.md, similar-cases.xlsx | D1–D4 围堵候选与证据；相似 8D 附根因/措施/有效性；供应商根因标 SQE 联合评审 | 338 |
| 34 | `equipment_oee_analysis` | wo, downtime, iot, loss_model | oee-loss.md, maintenance-priority.csv | 故障 Top20、MTBF/MTTR、六大损失；重复故障建议根因；设备密钥边缘脱敏 | 340 |
| 35 | `spare_forecast` | consumption, inventory, tooling, horizon | spare-forecast.xlsx, tooling-life.md | 故障率/库存/使用次数预测 3 月；高风险清单与建议量；工装更换窗口与停产影响；不下单 | 341 |
| 36 | `hazard_classification` | hazards, regs, matrix, freshness | hazard-classification.xlsx | 机械/电气/消防/危化/职业健康分类与等级；法规过期暂停结论；引具体条款 | 342 |
| 37 | `carbon_accounting` | energy, logistics, procurement, scopes | carbon-accounting.xlsx, data-gaps.md | 范围一/二/三核算与减排情景；缺计量给区间不伪造；披露需 EHS+财务复核 | 343 |
| 38 | `traceability_chain_check` | stats, bom, sample_top_n | trace-gaps.xlsx | 供应商批次→来料→上线→VIN 断链；可疑批次给受影响 VIN 范围；越权只返本厂 | 344 |
| 39 | `data_quality_rules` | specs, samples, types | dq-report.xlsx, rules.yaml | 完整性/唯一性/时效性/枚举规则生成与试跑；空值突增定位上游与影响报表；不写生产表 | 346 |
| 40 | `inventory_reconcile` | inv, cons, arrivals | inventory-gap.xlsx | 账实差异与差异率；低于安全库存给补货量与最晚到货；关联包装主数据；不下单 | 347 |
| 41 | `customs_precheck` | declarations, orders, shipments, countries | customs-precheck.md | 字段缺失/金额不一致/HS 归类疑点；涉管制转 EC；原产地证缺失列时限 | 348 |
| 42 | `line_balance_analysis` | times, processes, takt, stability | line-balance.xlsx, bottleneck.md | 节拍/平衡率/瓶颈/人员配置；波动大标需重测给样本量；工装变更需联合评审 | 349 |
| 43 | `layout_optimization` | layout, wip, logistics, fire_code | layout-options.md | 3 套候选含搬运距离/面积/投资；消防净宽强制校验；历史案例附收益与风险 | 350 |
| 44 | `supplier_audit_report` | records, checklist, photos, matrix | audit-report.md, ncr-list.xlsx | 200 检查项三态与证据引用；安全件重大 48h 围堵；需 SQE 主管+采购会签 | 351 |
| 45 | `incoming_quality_trend` | incoming, defects, batches, months | incoming-trend.xlsx, claim-evidence.md | 批次合格率趋势/Top 不良/排名；停线损失含工时与照片索引；证据不足不建议索赔 | 352 |
| 46 | `cost_analysis` | mode(breakdown\|reduction), bom, labor/quotes, should_cost | cost-breakdown.xlsx / cost-reduction.xlsx | 材料/人工/制造/物流四层；工厂差异归因；Top30 降本含金额/难度/责任；缺失标估算 | 353、354 |
| 47 | `fpna_analysis` | mode(scenario\|variance), assumptions/actuals, budget | budget-scenarios.xlsx / monthly-analysis.md | 三情景损益现金流；量价费归因；未关账拒绝；假设不一致列差异不覆盖 | 355、356 |
| 48 | `resume_screen` | resumes, jobs, human_confirm | shortlist.xlsx, match-reasons.json | 能力项证据与匹配分；只给排序建议，人工确认并记 override；信息不足不淘汰 | 357 |
| 49 | `comp_band_analysis` | comp, benchmark, regions, k_min | comp-band.xlsx, anomaly.json | 职级 P25/P50/P75 与带宽；倒挂给人数岗位不含姓名；样本<k 拒输出；工号化 | 358 |
| 50 | `export_control_review` | mode(classify\|deemed), items, countries, end_user | ec-screening.xlsx / deemed-export.md | ECCN/清单候选与依据；命中制裁名单立即阻断；可访问/需许可/禁止三态；脱敏可反推不放行 | 360、361 |
| 51 | `permission_audit` | policies, assets, labels | permission-audit.xlsx | 过度授权/长期未用/离职未回收；无标签机密目录标高风险；回收仅生成工单草稿 | 363 |
| 52 | `pmo_reporting` | mode(risk\|weekly), projects, deps/qms/plm | program-risk.xlsx / weekly-report.pptx+gate-pack.md | 里程碑/Gate 风险；关键路径延迟>5 天高危；统一口径重算；需项目经理确认 | 364、365 |
| 53 | `audit_sampling` | packages, tenders, registry, rate | audit-leads.xlsx | 抽样+围标/串标特征；关联方附股权/人员证据；线索非结论需审计师核实 | 367 |
| 54 | `expense_anomaly` | expenses, invoices, approvals, period | expense-anomaly.xlsx | 三单匹配；重复发票/超标/拆分；缺票标证据缺失；工号化仅审计组可见 | 368 |
| 55 | `standard_terminology_check` | standards, glossary, threshold | terminology-issues.xlsx, duplicate-cases.md | 同义异名/一名多义/版本冲突；跨部经验附来源与适用范围；不直接合并 | 369 |

---

# 四、覆盖率自检（US-301..US-369）

**逐条清单（69/69）**

- 研发·嵌入与车载：301、302、303、304
- 研发·硬件与结构：305、306、307、308
- 研发·工艺与制造研发：309、310、311
- 研发·测试/标定/功能安全：312、313、314、315、316、317、318
- 研发·NVH/CAE/IP：319、320、321、322、323、324、325
- 研发·文档/电芯/半导体：326、327、328、329、330、331、332
- 制造·计划与供应链：333、334、335、336
- 制造·质量/设备/EHS：337、338、339、340、341、342、343
- 制造·制造IT/物流/IE/SQE：344、345、346、347、348、349、350、351、352
- 职能·财务/HR/法务：353、354、355、356、357、358、359
- 职能·出口管制/信息安全：360、361、362、363
- 职能·PMO/产品/内审/知识管理：364、365、366、367、368、369

**任务类型分布（合计 69）**

| task_type | 数量 | 故事 |
|---|---|---|
| code_eval | 1 | 301 |
| code_dev | 1 | 314 |
| review | 26 | 302、303、305、306、308、309、317、320、322、325、330、331、336、337、342、345、348、350、359、360、361、362、363、364、366、367 |
| doc | 14 | 310、312、318、319、323、324、326、327、332、338、351、357、365、369 |
| data | 27 | 304、307、311、313、315、316、321、328、329、333、334、335、339、340、341、343、344、346、347、349、352、353、354、355、356、358、368 |

**分级分布（逐条以 WorkflowDef `clearance` 为准，合计 69）**：L1=1（369）；L2=15（319、320、326、327、328、333、334、340、341、342、343、347、349、350、366）；L3=42；L4=11（315、316、323、324、325、329、330、331、332、360、361）。
**领域 Cell 分布**：rnd 29、mfg 21、corp 17、semi 2、oversea 0（合计 69；海外域故事留待 US-4xx 扩展）。
**未覆盖检查**：`for i in 301..369` 全部在 §一 有对应 `id: US-3xx`；§三 handler `覆盖 US` 列并集 = 全 69 条，无孤儿故事、无重复定义。