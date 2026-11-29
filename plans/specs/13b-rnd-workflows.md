# 13b 大型科技制造企业研发企业 66 条 User Story 工作流编排规范

> 版本：v1.0 ｜ 日期：2026-11-22 ｜ 状态：设计稿
> 上游依据：`plans/usecases/rnd-type-rnd.md`（US-401..466 全文）、`00-architecture-brief.md`、
> `01a-domain-contract.md` §11/§13、`12-scheduling-policy-control.md`、`08-mcp-connector-catalog.md`、
> `agent-runtime/tidal_runtime/handlers/`（五类 Handler 契约与 params）。
> 定位：为研发型硬件企业每一条业务故事给出**可直接落引擎的 WorkflowDef**；与 大型科技制造企业工作流
> （13a）共享同一 schema、同一通用步骤库、同一分发/凭据/审计链路，差异仅在 `context_refs`、
> params、领域 handler 与 clearance。

---

## 0. 统一约定

### 0.1 WorkflowDef schema（与 大型科技制造企业 同构）

```yaml
WorkflowDef:
  id: US-4xx
  title: string
  task_type: code_dev | code_eval | review | doc | data
  priority: P0 | P1 | P2
  params_schema: {字段: 类型/约束}          # 提交时 Pydantic 边界校验；未知键拒绝；禁止密钥
  context_refs: ["mcp://连接器/资源?query"]  # 只存引用，不存数据/令牌；任务结束清除
  steps: [StepDef]                          # DAG；未写 needs 默认依赖前一步
  distribution: [git_push, file_sync, webhook, console]
  notification: {events: ["task.succeeded", "task.failed"], channels: [im, email, inapp]}
  clearance: L1 | L2 | L3 | L4
  checkpoint: 文本（步骤级检查点粒度）
```

```yaml
StepDef:
  id: sN
  type: fetch_context|git_clone|git_push|mcp_call|llm_infer|code_run|doc_transform|
        data_query|file_sync|notify|approval_gate|artifact_collect|<domain_handler>
  uses: common.<step> | domain.<handler>
  needs: [sM]        # 可选，扇出/汇聚时显式声明
  in: 输入（引用名）
  out: [输出名]
  retry: {max: N, backoff: exp|fixed}
  ckpt: false | "粒度说明"
```

硬约束（继承 01a §11/§13 与 research/04）：

1. 沙箱内**只有平台短时令牌**；代码托管/MCP/推送凭据由网关或 distributor 在服务端注入。
2. `context_refs` 只写「要访问什么」，不写令牌；经 `vault.use(cred_id, task_id, owner_uid)` 三重绑定解析。
3. 退避重试仅对可重试错误；`exit 75`（排水/抢占，已检查点）**不消耗**重试预算。
4. 产物只回传结论（指标/报告/patch/清单），原始权重、原图、原始坐标、图纸本体不得成为产物。
5. 所有产物落盘前过 DLP + 分类标记；L3 产物默认不可下载，导出走审批。

### 0.2 clearance 分级（L1–L4）与数据敏感级映射

| clearance | 含义 | 授权要求 | 数据敏感级映射 | 典型故事 |
|---|---|---|---|---|
| **L1** | 公开/内部 | 登录 + 角色模板；无项目 clearance | L0/L1 | 456、457、463 |
| **L2** | 项目内部 | 项目 clearance + 职能域成员；产物加密、按项目可见 | L2 | 固件/硬件/验证/支撑多数 |
| **L3** | 敏感研发域 | 项目 clearance + 算法/固件/硬件/验证域成员 + 出口资格；实时校验，回收即 drain | L3（四不） | 401–404、407、408、414、448、452、460、464 |
| **L4** | 涉密项目 | L3 全部 + 背景审查 + 双人授权 + 专属租户/节点池/存储/KMS/网络 | 涉密 L3 | 465 |

`clearance` 是**四维授权**（角色 × 项目 × 域 × 密级 + 出口资格）的 workflow 侧声明，
实际判定在 apiserver PEP（fail-closed）；workflow 还声明 `domains:`（algorithm/firmware/
hardware/verification/support）用于节点池、挂载卷、网络策略与 MCP 工具白名单选择。

### 0.3 通用步骤库（12 个，共享，引用即用）

| 引用 | 职责 | 关键约束 |
|---|---|---|
| `common.fetch_context` | 解析 `context_refs`，拉元数据/只读快照；连接器不可用时降级快照 | 只读；结果裁剪；行/列/字节上限；用户委托凭据 |
| `common.git_clone` | 只读浅克隆指定 repo/ref（JIT scoped token） | 禁 push/force；按 repo+ref 绑定；结束即吊销 |
| `common.git_push` | distributor 服务端 clone→apply→push 分支或建 MR | 非快进→MR 回退；绝不 force-push；owner 三重绑定 |
| `common.mcp_call` | 单次只读 MCP 工具调用（JSON-RPC 代理） | tool_uid 哈希钉住；参数约束；审计 fail-closed |
| `common.llm_infer` | 经 model-gateway 调域内模型 | 无公网；上下文限额与脱敏；token 计量 |
| `common.code_run` | gVisor 沙箱执行（编译/静态检查/脚本） | 命令白名单；只读根；资源限额；退出码约定 |
| `common.doc_transform` | docx/pdf/md/xlsx 转换、OCR、水印 | 集群内 mTLS；禁宏；大小上限 |
| `common.data_query` | 只读数据/SQL/数据目录查询 | 只读副本；强制 LIMIT；statement_timeout；列级脱敏 |
| `common.file_sync` | 交付物同步到用户文件空间 | 路径含 owner 前缀；跨前缀拒绝 |
| `common.notify` | 按 owner uid 多渠道通知 | 只发摘要+深链；禁原始数据 |
| `common.approval_gate` | L2/L3 审批令牌或双人授权 | 审批绑定 tool_uid+args_hash；过期失效 |
| `common.artifact_collect` | 产物登记、哈希、DLP、分类标记 | manifest 记输入哈希/版本；L3 不过 DLP 即阻断 |

领域 handler 一律 `uses: domain.<name>`，清单与实现要点见 §3。

### 0.4 context_refs 记法

`mcp://<连接器ID>/<资源路径>?<过滤>`，连接器 ID 取自 `08-mcp-connector-catalog.md` 与本类企业映射
（M-01 代码托管、M-02 CI、M-03 制品库、M-04 PLM、M-05 仿真、M-06 标注、M-07 模型仓库、
M-08 数据平台、M-09 专利库、M-10 知识库、M-11 工单、M-12 测试管理、M-13 IM、M-14 IAM、
M-15 SIEM/DLP、M-16 合规/标准库、M-17 EDA 许可、M-18 MES、M-19 试飞数据、M-20 HSM/KMS）。
对象存储统一 `s3://tidal-artifacts/<tenant>/<task>/`，交付物 `files://<uid>/`。

### 0.5 分发与通知

- `distribution` 默认 `console`（控制台查看/下载）；需写回代码仓时追加 `git_push`（建 MR，不推主干）；
  需交付文件追加 `file_sync`；需外部系统事件追加 `webhook`（白名单 + SSRF 防护）。
- `notification` 事件取 `task.succeeded`、`task.failed`、`artifact.ready`、`gate.blocked`、
  `approval.required`、`deadline.reminder`；渠道 `im`/`email`/`inapp`，只发 owner。

### 0.6 检查点、幂等与批量

- 检查点粒度写在 `checkpoint:`，扇出任务按分片/组合/数据集/板型/仓库/架次检查点。
- 幂等键：同一 `idempotency_key`（如 commit SHA、权重哈希、BOM 版本）返回既有任务。
- 父子任务用于矩阵（US-425）、分片扫描（US-408/414/459/464/466）；父任务汇总计数，
  `仅重跑失败项` 为一等能力。

---

## 1. 66 条 User Story 逐条 WorkflowDef

> 下列 workflow 均默认运行在 H800 节点闲置 CPU + 域内模型网关主链路；Agent Pod 不申请 GPU、
  不访问公网。`priority` 取自故事 P0/P1/P2；`task_type` 取故事主类型。

### 1.1 算法域（US-401..US-414）

```yaml
workflows:
  - id: US-401
    title: 夜间批量模型评测与指标对比
    task_type: code_eval
    priority: P0
    params_schema:
      candidate_refs: {type: "list[WeightRef]", min: 1, max: 16}   # {id, sha256}
      eval_sets: {type: "list[DatasetRef]", min: 1, max: 24}       # {id, version}
      metrics: {type: "list[enum]", default: [mAP, recall, fps]}
      gate: {type: "float", default: 0.0}                          # 低于门禁标记阻断
      model_alias: {type: str, default: deepseek-v4.1-flash-1017}
    context_refs:
      - "mcp://M-07/model-registry/checkpoints?ids=${candidate_refs}&meta_only=true"
      - "mcp://M-08/data-platform/datasets?ids=${eval_sets}&mount=ro"
      - "s3://tidal-artifacts/${tenant}/${task}/"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [candidate_refs, eval_sets], out: [ref_manifest], retry: 2, ckpt: false}
      - {id: s2, type: code_run, uses: domain.verify_ref_hash, needs: [s1], in: [ref_manifest], out: [verified_refs, failed_refs], retry: 1, ckpt: true}
      - {id: s3, type: model_eval, uses: domain.model_eval, needs: [s2], in: [verified_refs, eval_sets, metrics], out: [matrix_jsonl], retry: 1, ckpt: "per weight×eval_set"}
      - {id: s4, type: code_run, uses: domain.aggregate_eval, needs: [s3], in: [matrix_jsonl, gate], out: [summary_json, report_md], retry: 1, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [summary_json, report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按 (权重哈希, 评测集版本) 检查点；抢占恢复跳过已完成组合"

  - id: US-402
    title: 数据集回放轨迹精度回归
    task_type: code_eval
    priority: P0
    params_schema:
      repo: {type: "RepoRef"}                 # {url, ref}
      datasets: {type: "list[RosbagRef]", min: 1, max: 20}
      baseline_traj: {type: "ArtifactRef"}    # 基线轨迹引用
      ate_threshold_pct: {type: float, default: 10.0}
    context_refs:
      - "mcp://M-01/git/repos/${repo.url}?ref=${repo.ref}&ro=true"
      - "mcp://M-08/data-platform/rosbags?ids=${datasets}&mount=ro"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [datasets, baseline_traj], out: [ref_manifest], retry: 2, ckpt: false}
      - {id: s2, type: git_clone, uses: common.git_clone, in: [repo], out: [workspace], retry: 2, ckpt: false}
      - {id: s3, type: slam_replay, uses: domain.slam_replay, needs: [s1, s2], in: [workspace, datasets, baseline_traj], out: [ate_rpe_jsonl], retry: 1, ckpt: "per dataset"}
      - {id: s4, type: code_run, uses: domain.regression_gate, needs: [s3], in: [ate_rpe_jsonl, ate_threshold_pct], out: [report_md, blocked_list], retry: 1, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [report_md, blocked_list], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按数据集检查点；原始点云/图像不复制到产物"

  - id: US-403
    title: badcase 聚类与漏检归因
    task_type: review
    priority: P0
    params_schema:
      eval_result_uri: {type: "s3_uri"}
      sample_index_uri: {type: "s3_uri"}       # 仅样本 ID/标签，无原图
      max_clusters: {type: int, default: 12, le: 12}
      min_cluster_size: {type: int, default: 5}
    context_refs:
      - "mcp://M-08/data-platform/eval-results?uri=${eval_result_uri}"
      - "mcp://M-06/label-platform/samples?index=${sample_index_uri}&meta_only=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [eval_result_uri, sample_index_uri], out: [eval_rows, sample_index], retry: 2, ckpt: false}
      - {id: s2, type: badcase_cluster, uses: domain.badcase_cluster, in: [eval_rows, sample_index, max_clusters], out: [clusters_json], retry: 1, ckpt: "per shard"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [clusters_json, sample_index], out: [attribution_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [clusters_json, attribution_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按分片检查点；产物禁止任何图像二进制"

  - id: US-404
    title: 仿真场景批量回归
    task_type: code_eval
    priority: P0
    params_schema:
      repo: {type: "RepoRef"}
      scenario_set: {type: "ScenarioRef"}       # 按产品线隔离
      scenarios: {type: "list[str]", min: 1, max: 1000}
      gate_success_rate: {type: float, default: 0.95}
    context_refs:
      - "mcp://M-01/git/repos/${repo.url}?ref=${repo.ref}&ro=true"
      - "mcp://M-05/sim/scenario-sets/${scenario_set}?per_bu=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [scenario_set], out: [scenario_manifest], retry: 2, ckpt: false}
      - {id: s2, type: git_clone, uses: common.git_clone, in: [repo], out: [workspace], retry: 2, ckpt: false}
      - {id: s3, type: planning_sim, uses: domain.planning_sim, needs: [s1, s2], in: [workspace, scenarios], out: [sim_results_jsonl], retry: 1, ckpt: "per scenario shard"}
      - {id: s4, type: code_run, uses: domain.sim_aggregate, needs: [s3], in: [sim_results_jsonl, gate_success_rate], out: [summary_json, worst10_json, verdict], retry: 1, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [summary_json, worst10_json, verdict], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按场景分片检查点；崩溃场景记 ERROR 且不计入成功率分母；采集数据不离仿真域"

  - id: US-405
    title: 控制器参数寻优与频域分析
    task_type: code_eval
    priority: P1
    params_schema:
      plant_model_ref: {type: "mcp_ref"}        # 仿真平台被控对象
      param_grid: {type: "ParamGrid", max_combos: 500}
      metrics: {type: "list[enum]", default: [phase_margin, gain_margin, overshoot, settle_time]}
      neighborhood: {type: int, default: 3}
    context_refs:
      - "mcp://M-05/sim/plant-models/${plant_model_ref}"
      - "mcp://M-01/git/control-repo?ro=true"
    steps:
      - {id: s1, type: mcp_call, uses: common.mcp_call, in: [plant_model_ref], out: [plant_model], retry: 2, ckpt: false}
      - {id: s2, type: control_tune, uses: domain.control_tune, needs: [s1], in: [plant_model, param_grid], out: [tune_results_jsonl], retry: 1, ckpt: "per param group"}
      - {id: s3, type: code_run, uses: domain.stability_recommend, needs: [s2], in: [tune_results_jsonl, neighborhood], out: [pareto_json, recommend_json, bode_md], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [pareto_json, recommend_json, bode_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按参数组检查点；发散组标 UNSTABLE 并停止该组"

  - id: US-406
    title: 训练配置与脚本审查
    task_type: review
    priority: P1
    params_schema:
      snapshot_uri: {type: "s3_uri"}
      config_paths: {type: "list[str]", max: 50}
      code_paths: {type: "list[str]", max: 500}
    context_refs:
      - "mcp://M-01/git/snapshot?uri=${snapshot_uri}&ro=true"
      - "s3://tidal-artifacts/${tenant}/${task}/"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [snapshot_uri], out: [workspace], retry: 2, ckpt: false}
      - {id: s2, type: training_config_audit, uses: domain.training_config_audit, in: [workspace, config_paths, code_paths], out: [findings_json], retry: 1, ckpt: true}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [findings_json], out: [risk_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [findings_json, risk_report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "仅静态分析，不执行训练代码、不占 GPU；无需检查点"

  - id: US-407
    title: 算法代码域内 review（权重与数据不出域）
    task_type: review
    priority: P0
    params_schema:
      mr_ref: {type: "MrRef"}                   # repo + mr_id
      max_files: {type: int, default: 200}
      severity: {type: "enum", default: major}  # blocker/critical/major/minor
      weight_paths: {type: "list[str]", max: 100}  # 仅校验路径与哈希
    context_refs:
      - "mcp://M-01/git/mr/${mr_ref.repo}/${mr_ref.mr_id}/diff?ro=true"
      - "mcp://M-07/model-registry/metadata?by_path=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [mr_ref], out: [mr_diff, changed_files], retry: 2, ckpt: false}
      - {id: s2, type: code_run, uses: domain.weight_path_guard, needs: [s1], in: [changed_files, weight_paths], out: [path_audit], retry: 1, ckpt: true}
      - {id: s3, type: algo_mr_review, uses: domain.algo_mr_review, needs: [s1, s2], in: [mr_diff, max_files], out: [findings_jsonl], retry: 1, ckpt: "per file"}
      - {id: s4, type: llm_infer, uses: common.llm_infer, needs: [s3], in: [findings_jsonl], out: [review_md], retry: 2, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [findings_jsonl, review_md, path_audit], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, git_push]           # P1 经 distributor 回写 MR 评论；P0 仅 console
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按文件检查点；日志只有路径/哈希，不出现权重字节；模型只收必要片段"

  - id: US-408
    title: 模型权重与检查点登记核对
    task_type: data
    priority: P0
    params_schema:
      weight_bucket: {type: "s3_prefix"}
      registry_snapshot: {type: "mcp_ref"}
      shard_prefixes: {type: "list[str]", max: 500}
    context_refs:
      - "mcp://M-07/model-registry/registry?snapshot=${registry_snapshot}&ro=true"
      - "s3://tidal-artifacts/${tenant}/${task}/"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [registry_snapshot, weight_bucket], out: [registry_rows, bucket_manifest], retry: 2, ckpt: false}
      - {id: s2, type: weight_registry_audit, uses: domain.weight_registry_audit, in: [bucket_manifest, shard_prefixes], out: [hash_index_jsonl], retry: 1, ckpt: "per directory shard"}
      - {id: s3, type: code_run, uses: domain.registry_diff, needs: [s2], in: [hash_index_jsonl, registry_rows], out: [diff_report_json, pending_list], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [diff_report_json, pending_list], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, artifact.ready], channels: [im, inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按目录分片检查点；只读元数据与哈希，不复制权重内容"

  - id: US-409
    title: 量化剪枝评估报告
    task_type: code_eval
    priority: P1
    params_schema:
      baseline_ref: {type: "WeightRef"}
      schemes: {type: "list[QuantScheme]", min: 1, max: 32}
      target_npu: {type: str}
      acc_drop_limit: {type: float, default: 3.0}
    context_refs:
      - "mcp://M-07/model-registry/checkpoints/${baseline_ref}?meta_only=true"
      - "mcp://M-05/hil/benches?target=${target_npu}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [baseline_ref], out: [weight_meta], retry: 2, ckpt: false}
      - {id: s2, type: quant_prune_eval, uses: domain.quant_prune_eval, in: [weight_meta, schemes, target_npu], out: [scheme_results_jsonl], retry: 1, ckpt: "per scheme"}
      - {id: s3, type: code_run, uses: domain.pareto_frontier, needs: [s2], in: [scheme_results_jsonl, acc_drop_limit], out: [pareto_json, reject_json], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [pareto_json, reject_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按方案检查点；HIL 结果与权重哈希一一可追溯"

  - id: US-410
    title: 专利交底书技术方案初稿
    task_type: doc
    priority: P1
    params_schema:
      scheme_doc_uri: {type: "s3_uri"}
      experiment_metrics: {type: "s3_uri"}      # 已脱敏指标
      template: {type: "enum", default: patent_disclosure}
      search_patents: {type: bool, default: false}  # P1
    context_refs:
      - "mcp://M-09/patent/internal?query=${scheme_doc_uri}&ro=true"
      - "mcp://M-10/wiki/templates/patent-disclosure"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [scheme_doc_uri, experiment_metrics], out: [source_text, metrics_rows], retry: 2, ckpt: false}
      - {id: s2, type: llm_infer, uses: common.llm_infer, in: [source_text, metrics_rows, template], out: [draft_md], retry: 2, ckpt: "per chapter"}
      - {id: s3, type: code_run, uses: domain.citation_check, needs: [s2], in: [draft_md, metrics_rows], out: [citation_report], retry: 1, ckpt: true}
      - {id: s4, type: mcp_call, uses: common.mcp_call, needs: [s2], in: [scheme_doc_uri], out: [similar_patents], retry: 2, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s3, s4], in: [draft_md, citation_report, similar_patents], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [algorithm, support]
    checkpoint: "按章节检查点；输入 L3 → 产物 L2 加水印，禁含权重/数据集绝对路径"

  - id: US-411
    title: 跨产品线算法模块复用隔离审计
    task_type: review
    priority: P1
    params_schema:
      repos: {type: "list[RepoRef]", min: 1, max: 400}
      component_registry: {type: "mcp_ref"}
      scan_rules: {type: "list[str]", default: [unregistered_reuse, cross_domain_ref, classified_nonfrozen]}
    context_refs:
      - "mcp://M-01/git/org/repos?ids=${repos}&ro=true"
      - "mcp://M-03/artifacts/component-registry?snapshot=${component_registry}"
      - "mcp://M-04/plm/component-ownership"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [repos, component_registry], out: [repo_manifests, registry_rows], retry: 2, ckpt: false}
      - {id: s2, type: reuse_isolation_scan, uses: domain.reuse_isolation_scan, in: [repo_manifests, registry_rows, scan_rules], out: [findings_jsonl], retry: 1, ckpt: "per repo"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [findings_jsonl], out: [audit_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [findings_jsonl, audit_report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L2
    domains: [algorithm]
    checkpoint: "按仓库检查点；已登记且合规的复用只计数不列问题"

  - id: US-412
    title: 论文基线复现工程化
    task_type: code_dev
    priority: P2
    params_schema:
      paper_notes_uri: {type: "s3_uri"}        # 人工整理要点，不含受限内容
      dataset_ref: {type: "DatasetRef"}
      target_metrics: {type: "dict"}
      smoke_fraction: {type: float, default: 0.01}
    context_refs:
      - "mcp://M-08/data-platform/datasets/${dataset_ref}?mount=ro"
      - "mcp://M-01/git/repro-template?ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [paper_notes_uri, dataset_ref], out: [notes, dataset_schema], retry: 2, ckpt: false}
      - {id: s2, type: paper_repro, uses: domain.paper_repro, in: [notes, dataset_schema], out: [scripts_patch, readme_md], retry: 1, ckpt: "per stage"}
      - {id: s3, type: code_run, uses: common.code_run, needs: [s2], in: [scripts_patch, smoke_fraction], out: [smoke_log, smoke_ok], retry: 1, ckpt: true}
      - {id: s4, type: llm_infer, uses: common.llm_infer, needs: [s3], in: [smoke_log, target_metrics], out: [bias_analysis_md], retry: 2, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [scripts_patch, readme_md, bias_analysis_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, git_push]           # patch 以 MR 回退，不推主干
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按阶段检查点；试跑失败显式报告，不静默成功"

  - id: US-413
    title: 标注数据质量抽检
    task_type: data
    priority: P1
    params_schema:
      batch_id: {type: str}
      sample_size: {type: int, default: 500, le: 5000}
      error_types: {type: "list[enum]", default: [miss, mislabel, boundary]}
      annotator_stats: {type: bool, default: true}
    context_refs:
      - "mcp://M-06/label-platform/batches/${batch_id}/samples?mount=ro"
      - "mcp://M-08/data-platform/annotations?batch=${batch_id}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [batch_id], out: [batch_meta, sample_refs], retry: 2, ckpt: false}
      - {id: s2, type: label_quality_audit, uses: domain.label_quality_audit, in: [sample_refs, error_types, sample_size], out: [qc_jsonl], retry: 1, ckpt: "per batch shard"}
      - {id: s3, type: code_run, uses: domain.qc_aggregate, needs: [s2], in: [qc_jsonl, annotator_stats], out: [qc_report_md, rework_list], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [qc_report_md, rework_list], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按批次检查点；产物只留脱敏缩略图与统计，原图不复制"

  - id: US-414
    title: 训练数据去重与隐私合规扫描
    task_type: data
    priority: P0
    params_schema:
      datasets: {type: "list[DatasetRef]", min: 1, max: 20}
      dedup: {type: "DedupSpec", default: {exact: true, near: true, threshold: 0.9}}
      sensitive: {type: "list[enum]", default: [face, plate, geo, id]}
      authorization_labels: {type: "list[str]", default: []}
    context_refs:
      - "mcp://M-08/data-platform/datasets?ids=${datasets}&mount=ro"
      - "mcp://M-06/label-platform/authorization?ids=${datasets}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [datasets, authorization_labels], out: [dataset_manifest], retry: 2, ckpt: false}
      - {id: s2, type: dataset_privacy_dedup, uses: domain.dataset_privacy_dedup, in: [dataset_manifest, dedup, sensitive], out: [dedup_pairs_jsonl, sensitive_hits_jsonl], retry: 1, ckpt: "per data shard"}
      - {id: s3, type: code_run, uses: domain.compliance_block, needs: [s2], in: [dedup_pairs_jsonl, sensitive_hits_jsonl, authorization_labels], out: [cleaning_plan_json, blocked_batches], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [cleaning_plan_json, blocked_batches], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L3
    domains: [algorithm]
    checkpoint: "按数据分片检查点；只读扫描，删除仅出建议清单；产物不含原始人脸/车牌"
```

### 1.2 软件域（US-415..US-435，固件/系统/FPGA/端侧/云/APP/影像/SDET）

```yaml
workflows:
  - id: US-415
    title: 夜间全量编译与静态分析
    task_type: code_eval
    priority: P0
    params_schema:
      repo: {type: "RepoRef"}                  # 主干 SHA
      boards: {type: "list[BoardRef]", min: 1, max: 32}
      toolchain: {type: str}
      misra_baseline: {type: "ArtifactRef"}
    context_refs:
      - "mcp://M-01/git/repos/${repo.url}?ref=${repo.ref}&ro=true"
      - "mcp://M-02/ci/toolchains?name=${toolchain}"
      - "mcp://M-03/artifacts/misra-baseline?uri=${misra_baseline}"
    steps:
      - {id: s1, type: git_clone, uses: common.git_clone, in: [repo], out: [workspace], retry: 2, ckpt: false}
      - {id: s2, type: fetch_context, uses: common.fetch_context, in: [toolchain, misra_baseline], out: [toolchain_meta, baseline], retry: 2, ckpt: false}
      - {id: s3, type: firmware_build_matrix, uses: domain.firmware_build_matrix, needs: [s1, s2], in: [workspace, boards, toolchain_meta], out: [build_results_jsonl, logs], retry: 1, ckpt: "per board"}
      - {id: s4, type: code_run, uses: domain.misra_delta, needs: [s3], in: [build_results_jsonl, logs, baseline], out: [new_violations_json, summary_md], retry: 1, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [build_results_jsonl, new_violations_json, summary_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按板型检查点；同 SHA 幂等；仅列新增 MISRA 违规"

  - id: US-416
    title: 固件单元测试与 HIL 用例生成
    task_type: code_dev
    priority: P1
    params_schema:
      module_src_uri: {type: "s3_uri"}
      interface_spec_uri: {type: "s3_uri"}
      framework: {type: "enum", default: ceedling}
      min_cases: {type: int, default: 8}
    context_refs:
      - "mcp://M-01/git/module?uri=${module_src_uri}&ro=true"
      - "mcp://M-05/hil/bench-catalog"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [module_src_uri, interface_spec_uri], out: [module_src, iface_spec], retry: 2, ckpt: false}
      - {id: s2, type: hil_test_gen, uses: domain.hil_test_gen, in: [module_src, iface_spec, framework, min_cases], out: [tests_patch, hil_notes], retry: 1, ckpt: "per module"}
      - {id: s3, type: code_run, uses: common.code_run, needs: [s2], in: [tests_patch, framework], out: [compile_report, coverage_est], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [tests_patch, hil_notes, compile_report, coverage_est], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, git_push]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按模块检查点；无法模拟的寄存器访问单列「需 HIL」并给桩建议"

  - id: US-417
    title: 任务栈与内存占用分析
    task_type: data
    priority: P1
    params_schema:
      trace_uri: {type: "s3_uri"}
      map_uri: {type: "s3_uri"}
      stack_margin_threshold: {type: float, default: 15.0}
    context_refs:
      - "mcp://M-03/artifacts/map-files?uri=${map_uri}"
      - "s3://tidal-artifacts/${tenant}/${task}/"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [trace_uri, map_uri], out: [trace, map_file], retry: 2, ckpt: false}
      - {id: s2, type: rtos_trace_analysis, uses: domain.rtos_trace_analysis, in: [trace, map_file, stack_margin_threshold], out: [stack_watermark_json, heap_frag_json, irq_latency_json], retry: 1, ckpt: false}
      - {id: s3, type: artifact_collect, uses: common.artifact_collect, needs: [s2], in: [stack_watermark_json, heap_frag_json, irq_latency_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s4, type: notify, uses: common.notify, needs: [s3], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "无需检查点；map 缺失以可读错误失败，不输出臆测结果"

  - id: US-418
    title: OTA 差分包与回滚校验
    task_type: code_eval
    priority: P1
    params_schema:
      old_bin: {type: "ArtifactRef"}
      new_bin: {type: "ArtifactRef"}
      devices: {type: "list[DeviceRef]", min: 1, max: 50}
      power_cut_points: {type: "list[int]", default: [10, 50, 90]}
    context_refs:
      - "mcp://M-03/artifacts/binaries?refs=${old_bin},${new_bin}"
      - "mcp://M-05/hil/devices?ids=${devices}"
      - "mcp://M-20/hsm/signing-keys?purpose=ota&ref_only=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [old_bin, new_bin, devices], out: [bin_meta, device_meta], retry: 2, ckpt: false}
      - {id: s2, type: ota_diff_rollback, uses: domain.ota_diff_rollback, in: [bin_meta, device_meta, power_cut_points], out: [diff_pkg, upgrade_logs, rollback_logs], retry: 1, ckpt: "per device"}
      - {id: s3, type: code_run, uses: domain.ota_verify, needs: [s2], in: [diff_pkg, upgrade_logs, rollback_logs], out: [verify_report_md], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [diff_pkg, verify_report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按设备检查点；签名校验失败标为预期行为；私钥不出 HSM"

  - id: US-419
    title: 驱动代码 review 与寄存器访问审计
    task_type: review
    priority: P1
    params_schema:
      mr_ref: {type: "MrRef"}
      register_map_ref: {type: "mcp_ref"}
      rules: {type: "list[enum]", default: [range, barrier, blocking_in_isr]}
    context_refs:
      - "mcp://M-01/git/mr/${mr_ref.repo}/${mr_ref.mr_id}/diff?ro=true"
      - "mcp://M-10/wiki/chip-manuals/${register_map_ref}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [mr_ref, register_map_ref], out: [mr_diff, register_map], retry: 2, ckpt: false}
      - {id: s2, type: register_audit_review, uses: domain.register_audit_review, in: [mr_diff, register_map, rules], out: [findings_jsonl], retry: 1, ckpt: "per file"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [findings_jsonl], out: [review_md, manual_confirm], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [findings_jsonl, review_md, manual_confirm], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, git_push]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按文件检查点；动态地址列「需人工确认」，不误报为缺陷"

  - id: US-420
    title: 时序与资源报告审查（FPGA）
    task_type: code_eval
    priority: P1
    params_schema:
      rtl_repo: {type: "RepoRef"}
      constraints_uri: {type: "s3_uri"}
      target_part: {type: str}
      license_pool: {type: "mcp_ref"}
    context_refs:
      - "mcp://M-01/git/repos/${rtl_repo.url}?ref=${rtl_repo.ref}&ro=true"
      - "mcp://M-17/eda/licenses?pool=${license_pool}"
    steps:
      - {id: s1, type: git_clone, uses: common.git_clone, in: [rtl_repo], out: [workspace], retry: 2, ckpt: false}
      - {id: s2, type: fetch_context, uses: common.fetch_context, in: [constraints_uri, license_pool], out: [constraints, license_state], retry: 2, ckpt: false}
      - {id: s3, type: fpga_impl_review, uses: domain.fpga_impl_review, needs: [s1, s2], in: [workspace, constraints, target_part, license_state], out: [timing_json, resource_json, cdc_json], retry: 1, ckpt: "per stage: synth/impl/sta"}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [timing_json, resource_json, cdc_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按阶段检查点；License 不足为 QUEUED（非失败），显示预计等待"

  - id: US-421
    title: 协议一致性测试用例生成
    task_type: code_dev
    priority: P1
    params_schema:
      protocol_spec_uri: {type: "s3_uri"}
      state_machine_ref: {type: "mcp_ref"}
      min_exception_transitions: {type: int, default: 2}
    context_refs:
      - "mcp://M-10/wiki/protocol-specs?uri=${protocol_spec_uri}"
      - "mcp://M-12/testmgmt/state-machines/${state_machine_ref}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [protocol_spec_uri, state_machine_ref], out: [spec_sections, state_machine], retry: 2, ckpt: false}
      - {id: s2, type: protocol_conformance_gen, uses: domain.protocol_conformance_gen, in: [spec_sections, state_machine, min_exception_transitions], out: [testcases_jsonl, coverage_map], retry: 1, ckpt: "per chapter"}
      - {id: s3, type: code_run, uses: common.code_run, needs: [s2], in: [testcases_jsonl], out: [lint_report], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [testcases_jsonl, coverage_map, lint_report], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按章节检查点；依赖真实射频的用例标「需暗室」；导入测试管理为 P1 写回"

  - id: US-422
    title: MISRA/编码规范批量整改
    task_type: code_dev
    priority: P1
    params_schema:
      static_report_uri: {type: "s3_uri"}
      source_snapshot_uri: {type: "s3_uri"}
      patch_format: {type: "enum", default: git}
      auto_fix_only: {type: bool, default: true}
    context_refs:
      - "mcp://M-01/git/snapshot?uri=${source_snapshot_uri}&ro=true"
      - "mcp://M-02/ci/build-configs/misra"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [static_report_uri, source_snapshot_uri], out: [violations, workspace], retry: 2, ckpt: false}
      - {id: s2, type: misra_autofix, uses: domain.misra_autofix, in: [violations, workspace, auto_fix_only], out: [patches_jsonl, manual_list], retry: 1, ckpt: "per file"}
      - {id: s3, type: code_run, uses: common.code_run, needs: [s2], in: [patches_jsonl], out: [build_test_report], retry: 1, ckpt: true}
      - {id: s4, type: approval_gate, uses: common.approval_gate, needs: [s3], in: [patches_jsonl, build_test_report], out: [approval_token], retry: 0, ckpt: false}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [patches_jsonl, build_test_report, manual_list], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [git_push, console]            # 分文件 patch 建 MR；编译失败文件回退
    notification: {events: [task.succeeded, task.failed, approval.required], channels: [im, inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按文件检查点；改变控制流的修改标「需人工评审」并给前后对比"

  - id: US-423
    title: 崩溃 dump 解析与归因（固件）
    task_type: data
    priority: P1
    params_schema:
      dump_uris: {type: "list[s3_uri]", min: 1, max: 5000}
      symbol_ref: {type: "ArtifactRef"}
      cluster_threshold: {type: float, default: 0.85}
    context_refs:
      - "mcp://M-10/crash-platform/dumps?uris=${dump_uris}&meta_only=true"
      - "mcp://M-03/artifacts/symbols?uri=${symbol_ref}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [dump_uris, symbol_ref], out: [dump_meta, symbols], retry: 2, ckpt: false}
      - {id: s2, type: crash_cluster, uses: domain.crash_cluster, in: [dump_meta, symbols, cluster_threshold], out: [clusters_json, symbol_missing], retry: 1, ckpt: "per dump shard", args: {mode: firmware}}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [clusters_json], out: [rootcause_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s2, s3], in: [clusters_json, symbol_missing, rootcause_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按 dump 分片检查点；符号不匹配批次标「符号缺失」不出错误栈"

  - id: US-424
    title: SDK 接口变更对下游固件影响分析
    task_type: review
    priority: P2
    params_schema:
      old_header_uri: {type: "s3_uri"}
      new_header_uri: {type: "s3_uri"}
      downstream_repos: {type: "list[RepoRef]", min: 1, max: 400}
    context_refs:
      - "mcp://M-01/git/repos?ids=${downstream_repos}&ro=true"
      - "mcp://M-03/artifacts/sdk-releases?meta_only=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [old_header_uri, new_header_uri, downstream_repos], out: [header_diff, repo_manifests, skipped], retry: 2, ckpt: false}
      - {id: s2, type: sdk_impact_analysis, uses: domain.sdk_impact_analysis, in: [header_diff, repo_manifests], out: [impact_jsonl, abi_breaks], retry: 1, ckpt: "per repo"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [impact_jsonl, abi_breaks], out: [impact_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [impact_report_md, skipped], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按仓库检查点；无权限仓记「因权限跳过 N 个仓」，不静默遗漏"

  - id: US-425
    title: 多芯片/多板型 CI 矩阵构建
    task_type: code_eval
    priority: P0
    params_schema:
      repo: {type: "RepoRef"}
      chips: {type: "list[enum]", min: 1, max: 8}
      boards: {type: "list[BoardRef]", min: 1, max: 32}
      configs: {type: "list[enum]", min: 1, max: 4}
      sign: {type: bool, default: true}
      max_concurrency: {type: int, default: 36}
    context_refs:
      - "mcp://M-01/git/repos/${repo.url}?ref=${repo.ref}&ro=true"
      - "mcp://M-02/ci/build-farm?capability=multi-chip"
      - "mcp://M-03/artifacts/project/${repo.url}?rw=controlled"
    steps:
      - {id: s1, type: git_clone, uses: common.git_clone, in: [repo], out: [workspace], retry: 2, ckpt: false}
      - {id: s2, type: code_run, uses: domain.expand_matrix, in: [chips, boards, configs], out: [matrix_cells], retry: 1, ckpt: false}
      - {id: s3, type: firmware_build_matrix, uses: domain.firmware_build_matrix, needs: [s1, s2], in: [workspace, matrix_cells, sign], out: [child_results_jsonl, artifacts], retry: 1, ckpt: "per cell（父子任务）"}
      - {id: s4, type: code_run, uses: domain.matrix_summary, needs: [s3], in: [child_results_jsonl], out: [summary_json, env_failures], retry: 1, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [summary_json, artifacts], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按 {芯片×板型×配置} 组合检查点；父任务汇总成功/失败/跳过；超配额显示排队预估"

  - id: US-426
    title: 低功耗模式时序验证脚本
    task_type: code_dev
    priority: P2
    params_schema:
      power_spec_uri: {type: "s3_uri"}
      gpio_timing_uri: {type: "s3_uri"}
      modes: {type: "list[enum]", min: 1, max: 8}
      bench_ref: {type: "mcp_ref"}
    context_refs:
      - "mcp://M-19/test-data/power-benches?ref=${bench_ref}"
      - "mcp://M-03/artifacts/board-specs?uri=${power_spec_uri}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [power_spec_uri, gpio_timing_uri, bench_ref], out: [power_spec, gpio_def, bench_state], retry: 2, ckpt: false}
      - {id: s2, type: power_timing_verify, uses: domain.power_timing_verify, in: [power_spec, gpio_def, modes], out: [test_scripts], retry: 1, ckpt: "per mode"}
      - {id: s3, type: code_run, uses: common.code_run, needs: [s2], in: [test_scripts, bench_state], out: [timing_json, waveform_refs], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [test_scripts, timing_json, waveform_refs], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, git_push]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [firmware]
    checkpoint: "按模式检查点；测试台不可用为可重试错误并保留已生成脚本"

  - id: US-427
    title: 多机型兼容静态检查（APP）
    task_type: review
    priority: P1
    params_schema:
      package_ref: {type: "ArtifactRef"}       # APK/IPA
      device_matrix: {type: "list[DeviceRef]", min: 1, max: 100}
      min_os_versions: {type: "dict"}
    context_refs:
      - "mcp://M-03/artifacts/mobile-packages?uri=${package_ref}"
      - "mcp://M-10/wiki/mobile-device-matrix?ids=${device_matrix}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [package_ref, device_matrix], out: [pkg_meta, device_matrix], retry: 2, ckpt: false}
      - {id: s2, type: mobile_compat_scan, uses: domain.mobile_compat_scan, in: [pkg_meta, device_matrix, min_os_versions], out: [compat_findings_jsonl], retry: 1, ckpt: false}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [compat_findings_jsonl], out: [risk_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [compat_findings_jsonl, risk_report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [software]
    checkpoint: "无需检查点；纯静态，不安装不联网，产物不含用户数据"

  - id: US-428
    title: ISP/编码参数批量回归
    task_type: code_eval
    priority: P1
    params_schema:
      param_sets: {type: "list[IspParamSet]", min: 1, max: 64}
      sample_set: {type: "DatasetRef"}
      metrics: {type: "list[enum]", default: [psnr, ssim, delta_e, noise]}
      noise_regression_threshold: {type: float, default: 0.03}
    context_refs:
      - "mcp://M-08/data-platform/sample-sets/${sample_set}?mount=ro"
      - "mcp://M-01/git/isp-pipeline?ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [sample_set], out: [sample_manifest], retry: 2, ckpt: false}
      - {id: s2, type: isp_param_regression, uses: domain.isp_param_regression, in: [param_sets, sample_manifest], out: [metrics_jsonl, comparison_refs], retry: 1, ckpt: "per param set"}
      - {id: s3, type: code_run, uses: domain.isp_gate, needs: [s2], in: [metrics_jsonl, noise_regression_threshold], out: [regression_list, report_md], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [regression_list, report_md, comparison_refs], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [inapp]}
    clearance: L3
    domains: [software, algorithm]
    checkpoint: "按参数组检查点；样张 L3，仅输出脱敏缩略图与指标"

  - id: US-429
    title: 接口契约一致性检查
    task_type: review
    priority: P1
    params_schema:
      openapi_old_uri: {type: "s3_uri"}
      openapi_new_uri: {type: "s3_uri"}
      sdk_config_uri: {type: "s3_uri"}
      device_protocol_uri: {type: "s3_uri"}
    context_refs:
      - "mcp://M-01/git/sdk?uri=${sdk_config_uri}&ro=true"
      - "mcp://M-03/artifacts/openapi?meta_only=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [openapi_old_uri, openapi_new_uri, sdk_config_uri, device_protocol_uri], out: [contract_inputs], retry: 2, ckpt: false}
      - {id: s2, type: contract_compat_check, uses: domain.contract_compat_check, in: [contract_inputs], out: [diff_json, breaking_list, manual_confirm], retry: 1, ckpt: false}
      - {id: s3, type: artifact_collect, uses: common.artifact_collect, needs: [s2], in: [diff_json, breaking_list, manual_confirm], out: [manifest], retry: 2, ckpt: false}
      - {id: s4, type: notify, uses: common.notify, needs: [s3], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [inapp]}
    clearance: L2
    domains: [software]
    checkpoint: "无需检查点；破坏性变更列出全部读取方；动态字段单列"

  - id: US-430
    title: 安全扫描与代码审查（域内云服务）
    task_type: review
    priority: P1
    params_schema:
      repo: {type: "RepoRef"}
      scanners: {type: "list[enum]", default: [sast, sca, config_baseline]}
      base_image: {type: str}
      generate_patch: {type: bool, default: true}
    context_refs:
      - "mcp://M-01/git/repos/${repo.url}?ref=${repo.ref}&ro=true"
      - "mcp://M-03/artifacts/dependencies?repo=${repo.url}"
      - "mcp://M-16/compliance/vuln-db?version=latest"
    steps:
      - {id: s1, type: git_clone, uses: common.git_clone, in: [repo], out: [workspace], retry: 2, ckpt: false}
      - {id: s2, type: fetch_context, uses: common.fetch_context, in: [repo], out: [deps, vuln_db], retry: 2, ckpt: false}
      - {id: s3, type: sast_triage, uses: domain.sast_triage, needs: [s1, s2], in: [workspace, deps, vuln_db, scanners], out: [findings_jsonl], retry: 1, ckpt: "per scanner"}
      - {id: s4, type: code_run, uses: common.code_run, needs: [s3], in: [findings_jsonl, generate_patch], out: [fix_patches, verify_log], retry: 1, ckpt: true}
      - {id: s5, type: approval_gate, uses: common.approval_gate, needs: [s4], in: [fix_patches], out: [approval_token], retry: 0, ckpt: false}
      - {id: s6, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [findings_jsonl, fix_patches, verify_log], out: [manifest], retry: 2, ckpt: false}
      - {id: s7, type: notify, uses: common.notify, needs: [s6], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, git_push]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L2
    domains: [software]
    checkpoint: "按仓库检查点；密钥只留指纹与行号；patch 应用后须可编译且不引入新告警"

  - id: US-431
    title: 崩溃日志聚类与归因（APP）
    task_type: data
    priority: P1
    params_schema:
      time_window_days: {type: int, default: 7, le: 30}
      versions: {type: "list[str]", max: 20}
      max_clusters: {type: int, default: 20}
    context_refs:
      - "mcp://M-10/crash-platform/issues?days=${time_window_days}&redact=true"
      - "mcp://M-01/git/release-tags?versions=${versions}&meta_only=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [time_window_days, versions], out: [crash_rows, release_meta], retry: 2, ckpt: false}
      - {id: s2, type: crash_cluster, uses: domain.crash_cluster, in: [crash_rows, release_meta, max_clusters], out: [clusters_json, commit_links], retry: 1, ckpt: "per version", args: {mode: app}}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [clusters_json, commit_links], out: [attribution_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [clusters_json, attribution_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [software]
    checkpoint: "按版本检查点；设备标识哈希化后方可落产物"

  - id: US-432
    title: SDK 文档与示例代码同步
    task_type: doc
    priority: P1
    params_schema:
      api_diff_uri: {type: "s3_uri"}
      doc_repo: {type: "RepoRef"}
      languages: {type: "list[enum]", default: [zh, en]}
      require_examples: {type: bool, default: true}
    context_refs:
      - "mcp://M-01/git/docs?repo=${doc_repo.url}&ro=true"
      - "mcp://M-10/wiki/sdk-doc-style-guide"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [api_diff_uri, doc_repo], out: [api_diff, doc_tree], retry: 2, ckpt: false}
      - {id: s2, type: sdk_doc_sync, uses: domain.sdk_doc_sync, in: [api_diff, doc_tree, languages, require_examples], out: [docs_patch, sample_patches], retry: 1, ckpt: "per interface"}
      - {id: s3, type: code_run, uses: common.code_run, needs: [s2], in: [sample_patches], out: [compile_report], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [docs_patch, sample_patches, compile_report], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [git_push, console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L1
    domains: [software, support]
    checkpoint: "按接口检查点；示例编译失败则不发布该示例；内部地址替换为占位符"

  - id: US-433
    title: 打包与签名合规检查
    task_type: review
    priority: P2
    params_schema:
      package_ref: {type: "ArtifactRef"}
      dependency_manifest_uri: {type: "s3_uri"}
      license_policy: {type: "mcp_ref"}
    context_refs:
      - "mcp://M-03/artifacts/installers?uri=${package_ref}"
      - "mcp://M-20/hsm/certificates?verify=true"
      - "mcp://M-16/compliance/license-policy?ref=${license_policy}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [package_ref, dependency_manifest_uri, license_policy], out: [pkg_meta, deps, policy], retry: 2, ckpt: false}
      - {id: s2, type: package_compliance_check, uses: domain.package_compliance_check, in: [pkg_meta, deps, policy], out: [signature_json, license_findings, malware_findings], retry: 1, ckpt: false}
      - {id: s3, type: code_run, uses: domain.release_gate, needs: [s2], in: [signature_json, license_findings, malware_findings], out: [release_report_md, blocked], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [release_report_md, blocked], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [inapp]}
    clearance: L2
    domains: [software]
    checkpoint: "无需检查点；签名过期即阻断发布；GPL 冲突给替代建议"

  - id: US-434
    title: 多语言文案抽取与缺失键检查
    task_type: doc
    priority: P1
    params_schema:
      repo: {type: "RepoRef"}
      resource_paths: {type: "list[str]", max: 200}
      languages: {type: "list[str]", min: 1, max: 40}
      glossary_uri: {type: "s3_uri"}
    context_refs:
      - "mcp://M-01/git/repos/${repo.url}?ref=${repo.ref}&ro=true"
      - "mcp://M-13/tms/projects?repo=${repo.url}&ro=true"
    steps:
      - {id: s1, type: git_clone, uses: common.git_clone, in: [repo], out: [workspace], retry: 2, ckpt: false}
      - {id: s2, type: fetch_context, uses: common.fetch_context, in: [languages, glossary_uri], out: [glossary, tms_state], retry: 2, ckpt: false}
      - {id: s3, type: i18n_key_audit, uses: domain.i18n_key_audit, needs: [s1, s2], in: [workspace, resource_paths, languages, glossary], out: [keys_jsonl, missing_json, placeholder_errors], retry: 1, ckpt: "per language"}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [keys_jsonl, missing_json, placeholder_errors], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L1
    domains: [software, support]
    checkpoint: "按语言检查点；含未发布名称的文案按 L2 标记禁出域"

  - id: US-435
    title: flaky 用例归因
    task_type: data
    priority: P1
    params_schema:
      results_window_days: {type: int, default: 7, le: 30}
      suite_refs: {type: "list[str]", max: 100}
      flake_threshold: {type: float, default: 0.05}
    context_refs:
      - "mcp://M-12/testmgmt/results?days=${results_window_days}&suites=${suite_refs}"
      - "mcp://M-02/ci/logs?days=${results_window_days}&tail=500"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [results_window_days, suite_refs], out: [result_rows, log_refs], retry: 2, ckpt: false}
      - {id: s2, type: flaky_triage, uses: domain.flaky_triage, in: [result_rows, log_refs, flake_threshold], out: [flaky_jsonl, attribution_jsonl], retry: 1, ckpt: "per day"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [attribution_jsonl], out: [triage_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [flaky_jsonl, triage_report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [software, verification]
    checkpoint: "按天分片检查点；真实断言错误不得建议隔离"
```

### 1.3 硬件域（US-436..US-445）

```yaml
workflows:
  - id: US-436
    title: 结构件 DFM 规则检查
    task_type: review
    priority: P1
    params_schema:
      cad_models: {type: "list[CadRef]", min: 1, max: 200}
      rule_set: {type: "mcp_ref"}
      processes: {type: "list[enum]", default: [cnc, die_cast, injection]}
      min_wall_mm: {type: float, default: 1.0}
    context_refs:
      - "mcp://M-04/plm/cad-exports?ids=${cad_models}&ro=true"
      - "mcp://M-05/sim/dfm-rules/${rule_set}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [cad_models, rule_set], out: [model_manifest, rules], retry: 2, ckpt: false}
      - {id: s2, type: dfm_rule_check, uses: domain.dfm_rule_check, in: [model_manifest, rules, processes, min_wall_mm], out: [dfm_findings_jsonl, annotated_refs], retry: 1, ckpt: "per part"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [dfm_findings_jsonl], out: [suggestion_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s2, s3], in: [dfm_findings_jsonl, annotated_refs, suggestion_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware]
    checkpoint: "按零件检查点；产物仅标注截图与规则结果，不含原始 CAD"

  - id: US-437
    title: PCB DFM/DRC 审查清单
    task_type: review
    priority: P1
    params_schema:
      pcb_project_ref: {type: "mcp_ref"}
      fabrication_capability_ref: {type: "mcp_ref"}
      layers: {type: int, default: 12}
    context_refs:
      - "mcp://M-04/plm/pcb-projects/${pcb_project_ref}?ro=true"
      - "mcp://M-17/eda/capability-tables?ref=${fabrication_capability_ref}"
      - "mcp://M-09/component-library?ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [pcb_project_ref, fabrication_capability_ref], out: [pcb_meta, capability], retry: 2, ckpt: false}
      - {id: s2, type: pcb_drc_review, uses: domain.pcb_drc_review, in: [pcb_meta, capability, layers], out: [drc_findings_jsonl], retry: 1, ckpt: "per board"}
      - {id: s3, type: artifact_collect, uses: common.artifact_collect, needs: [s2], in: [drc_findings_jsonl], out: [manifest], retry: 2, ckpt: false}
      - {id: s4, type: notify, uses: common.notify, needs: [s3], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware]
    checkpoint: "按板检查点；只分析不修改原始设计；规则引用厂商能力条目"

  - id: US-438
    title: 热仿真结果汇总与裕量报告
    task_type: code_eval
    priority: P2
    params_schema:
      working_conditions: {type: "list[ThermalCase]", min: 1, max: 64}
      cad_ref: {type: "CadRef"}
      junction_limit_c: {type: float}
    context_refs:
      - "mcp://M-05/sim/thermal?project=${cad_ref}"
      - "mcp://M-04/plm/cad-exports/${cad_ref}?ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [working_conditions, cad_ref], out: [case_inputs], retry: 2, ckpt: false}
      - {id: s2, type: thermal_sim_review, uses: domain.thermal_sim_review, in: [case_inputs, cad_ref], out: [thermal_results_jsonl, failure_snapshots], retry: 1, ckpt: "per case"}
      - {id: s3, type: code_run, uses: domain.thermal_margin, needs: [s2], in: [thermal_results_jsonl, junction_limit_c], out: [summary_md, derating_suggestions], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [summary_md, derating_suggestions, failure_snapshots], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [inapp]}
    clearance: L2
    domains: [hardware]
    checkpoint: "按工况检查点；仿真失败保留输入快照以便复现"

  - id: US-439
    title: MTF 测试数据批量分析
    task_type: data
    priority: P1
    params_schema:
      test_data_uri: {type: "s3_uri"}
      batch_ids: {type: "list[str]", max: 100}
      metrics: {type: "list[enum]", default: [mtf50, distortion, veiling_glare]}
      consistency_threshold: {type: float, default: 0.05}
    context_refs:
      - "mcp://M-19/test-data/optical?uri=${test_data_uri}&meta_only=true"
      - "mcp://M-04/plm/supplier-batches?ids=${batch_ids}&mask_price=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [test_data_uri, batch_ids], out: [measurement_rows, batch_meta], retry: 2, ckpt: false}
      - {id: s2, type: optical_mtf_analysis, uses: domain.optical_mtf_analysis, in: [measurement_rows, metrics], out: [mtf_stats_json, anomaly_batches], retry: 1, ckpt: "per batch"}
      - {id: s3, type: code_run, uses: domain.optical_yield, needs: [s2], in: [mtf_stats_json, consistency_threshold], out: [yield_report_md, cpk_json], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [yield_report_md, cpk_json, anomaly_batches], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware]
    checkpoint: "按批次检查点；产物按 L2 管控，屏蔽供应商价格"

  - id: US-440
    title: 天线仿真参数扫描汇总
    task_type: code_eval
    priority: P2
    params_schema:
      param_grid: {type: "ParamGrid", max_combos: 500}
      project_ref: {type: "mcp_ref"}            # HFSS/CST 工程
      targets: {type: "dict"}                   # 谐振频率/带宽/增益要求
      license_pool: {type: "mcp_ref"}
    context_refs:
      - "mcp://M-05/sim/rf-projects/${project_ref}"
      - "mcp://M-17/eda/licenses?pool=${license_pool}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [project_ref, license_pool], out: [project_meta, license_state], retry: 2, ckpt: false}
      - {id: s2, type: rf_sweep_review, uses: domain.rf_sweep_review, in: [project_meta, param_grid, license_state], out: [sweep_results_jsonl], retry: 1, ckpt: "per parameter group"}
      - {id: s3, type: code_run, uses: domain.rf_optimum, needs: [s2], in: [sweep_results_jsonl, targets], out: [summary_md, optimum_json, infeasible_list], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [summary_md, optimum_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware]
    checkpoint: "按参数组检查点；License 受限时 QUEUED 并显示预计等待"

  - id: US-441
    title: BOM 替代料合规扫描（出口管制/RoHS/REACH）
    task_type: data
    priority: P0
    params_schema:
      bom_uri: {type: "s3_uri"}
      compliance_rule_version: {type: "mcp_ref"}
      check: {type: "list[enum]", default: [export_control, rohs, reach, single_source]}
    context_refs:
      - "mcp://M-16/compliance/rules?version=${compliance_rule_version}"
      - "mcp://M-04/plm/bom?uri=${bom_uri}&ro=true"
      - "mcp://M-09/component-library?ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [bom_uri, compliance_rule_version], out: [bom_rows, rule_set], retry: 2, ckpt: false}
      - {id: s2, type: bom_compliance_scan, uses: domain.bom_compliance_scan, in: [bom_rows, rule_set, check], out: [component_status_jsonl], retry: 1, ckpt: "per BOM shard"}
      - {id: s3, type: code_run, uses: domain.compliance_summary, needs: [s2], in: [component_status_jsonl], out: [risk_report_md, alternatives_json], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [risk_report_md, alternatives_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L2
    domains: [hardware, support]
    checkpoint: "按 BOM 分片检查点；报告记录规则库版本，结果可复现"

  - id: US-442
    title: 试产问题聚类与 DFM 反馈
    task_type: data
    priority: P1
    params_schema:
      issue_source: {type: "mcp_ref"}           # 试产问题单
      mes_query: {type: "str"}
      max_clusters: {type: int, default: 15}
      mask_supplier: {type: bool, default: true}
    context_refs:
      - "mcp://M-11/tickets/pilot-issues?source=${issue_source}"
      - "mcp://M-18/mes/defects?query=${mes_query}&readonly=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [issue_source, mes_query], out: [issue_rows, defect_rows], retry: 2, ckpt: false}
      - {id: s2, type: npi_issue_cluster, uses: domain.npi_issue_cluster, in: [issue_rows, defect_rows, max_clusters], out: [clusters_json], retry: 1, ckpt: "per workstation"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [clusters_json], out: [dfm_feedback_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [clusters_json, dfm_feedback_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware, verification]
    checkpoint: "按工站检查点；供应商名称按 L2 管控，不出现采购价格"

  - id: US-443
    title: 图纸变更影响分析
    task_type: review
    priority: P2
    params_schema:
      drawing_ref: {type: "mcp_ref"}
      change_description: {type: str, max: 4000}
      include_docs: {type: bool, default: true}
    context_refs:
      - "mcp://M-04/plm/bom-structure?drawing=${drawing_ref}"
      - "mcp://M-04/plm/change-history?drawing=${drawing_ref}"
      - "mcp://M-10/wiki/manufacturing-docs?by_drawing=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [drawing_ref, change_description], out: [bom_structure, change_history, doc_refs], retry: 2, ckpt: false}
      - {id: s2, type: drawing_change_impact, uses: domain.drawing_change_impact, in: [bom_structure, change_history, change_description], out: [impact_json, data_gaps], retry: 1, ckpt: false}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [impact_json, doc_refs], out: [impact_report_md, owners_json], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s2, s3], in: [impact_report_md, owners_json, data_gaps], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware]
    checkpoint: "无需检查点；BOM 不完整时明确提示数据缺口，不给出不完整结论"

  - id: US-444
    title: 设计评审 checklist 生成
    task_type: doc
    priority: P1
    params_schema:
      project_stage: {type: "enum"}              # EVT/DVT/PVT/MP
      product_type: {type: "enum"}
      dimensions: {type: "list[enum]", default: [electrical, structure, optical, thermal, compliance]}
      history_issue_lib: {type: "mcp_ref"}
      classified: {type: bool, default: false}
    context_refs:
      - "mcp://M-04/plm/projects?stage=${project_stage}"
      - "mcp://M-10/wiki/review-checklists?product=${product_type}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [project_stage, product_type, history_issue_lib], out: [template_inputs], retry: 2, ckpt: false}
      - {id: s2, type: design_checklist_gen, uses: domain.design_checklist_gen, in: [template_inputs, dimensions, classified], out: [checklist_md, key_items], retry: 1, ckpt: false}
      - {id: s3, type: artifact_collect, uses: common.artifact_collect, needs: [s2], in: [checklist_md, key_items], out: [manifest], retry: 2, ckpt: false}
      - {id: s4, type: notify, uses: common.notify, needs: [s3], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware, support]
    checkpoint: "无需检查点；涉密项目不引用其他项目具体案例，仅保留通用判据"

  - id: US-445
    title: 元器件 EOL/生命周期风险扫描
    task_type: data
    priority: P1
    params_schema:
      bom_uris: {type: "list[s3_uri]", min: 1, max: 50}
      lifecycle_lib_ref: {type: "mcp_ref"}
      lead_time_threshold_weeks: {type: int, default: 26}
    context_refs:
      - "mcp://M-09/component-lifecycle?ref=${lifecycle_lib_ref}&data_freshness=true"
      - "mcp://M-04/plm/bom?uris=${bom_uris}&ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [bom_uris, lifecycle_lib_ref], out: [bom_rows, lifecycle_rows], retry: 2, ckpt: false}
      - {id: s2, type: component_lifecycle_scan, uses: domain.component_lifecycle_scan, in: [bom_rows, lifecycle_rows, lead_time_threshold_weeks], out: [lifecycle_findings_jsonl], retry: 1, ckpt: "per BOM shard"}
      - {id: s3, type: code_run, uses: domain.lifecycle_summary, needs: [s2], in: [lifecycle_findings_jsonl], out: [risk_report_md, alternatives_json], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [risk_report_md, alternatives_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [hardware]
    checkpoint: "按 BOM 分片检查点；数据过期时标注新鲜度，不假装准确"
```

### 1.4 验证域（US-446..US-453）

```yaml
workflows:
  - id: US-446
    title: 需求到系统测试用例生成
    task_type: doc
    priority: P1
    params_schema:
      requirement_doc_uri: {type: "s3_uri"}
      requirement_version: {type: str}
      history_case_lib: {type: "mcp_ref"}
      dimensions: {type: "list[enum]", default: [normal, boundary, exception]}
    context_refs:
      - "mcp://M-04/plm/requirements?version=${requirement_version}"
      - "mcp://M-12/testmgmt/case-library?ref=${history_case_lib}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [requirement_doc_uri, history_case_lib], out: [requirements, history_cases], retry: 2, ckpt: false}
      - {id: s2, type: req_testcase_gen, uses: domain.req_testcase_gen, in: [requirements, history_cases, dimensions], out: [testcases_jsonl, coverage_matrix, ambiguous_list], retry: 1, ckpt: "per chapter"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [ambiguous_list], out: [clarification_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s2, s3], in: [testcases_jsonl, coverage_matrix, clarification_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [verification]
    checkpoint: "按章节检查点；歧义需求列「待澄清」，复用历史用例标注来源"

  - id: US-447
    title: 加速寿命数据分析
    task_type: data
    priority: P1
    params_schema:
      life_data_uri: {type: "s3_uri"}
      distribution: {type: "enum", default: weibull}   # weibull/lognormal
      confidence: {type: float, default: 0.90}
      acceleration_model: {type: "enum", default: arrhenius}
    context_refs:
      - "mcp://M-19/test-data/reliability?uri=${life_data_uri}&ro=true"
      - "mcp://M-16/compliance/standards?domain=reliability"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [life_data_uri], out: [life_rows, standard_ref], retry: 2, ckpt: false}
      - {id: s2, type: reliability_weibull, uses: domain.reliability_weibull, in: [life_rows, distribution, confidence, acceleration_model], out: [fit_params, mtbf, ci_json, failure_modes], retry: 1, ckpt: false}
      - {id: s3, type: artifact_collect, uses: common.artifact_collect, needs: [s2], in: [fit_params, mtbf, ci_json, failure_modes], out: [manifest], retry: 2, ckpt: false}
      - {id: s4, type: notify, uses: common.notify, needs: [s3], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, data_quality_warning], channels: [inapp]}
    clearance: L2
    domains: [verification]
    checkpoint: "无需检查点；样本量不足标「置信度不足」；异常点单列并说明剔除理由"

  - id: US-448
    title: 飞行日志批量解析与异常定位
    task_type: data
    priority: P1
    params_schema:
      flight_logs: {type: "list[FlightLogRef]", min: 1, max: 200}
      detect: {type: "list[enum]", default: [attitude, power, gps_jump, crash_precursor]}
      geo_precision: {type: "enum", default: grid_100m}
    context_refs:
      - "mcp://M-19/flight-data/logs?ids=${flight_logs}&mount=ro"
      - "mcp://M-19/maps/internal?ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [flight_logs], out: [log_manifest], retry: 2, ckpt: false}
      - {id: s2, type: flight_log_analysis, uses: domain.flight_log_analysis, in: [log_manifest, detect], out: [anomaly_jsonl, time_windows], retry: 1, ckpt: "per flight"}
      - {id: s3, type: code_run, uses: domain.geo_reduce, needs: [s2], in: [anomaly_jsonl, geo_precision], out: [desensitized_json, gps_cases], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [desensitized_json, gps_cases], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L3
    domains: [verification]
    checkpoint: "按架次检查点；坐标降精度/相对化，原始坐标不出验证域"

  - id: US-449
    title: 认证标准差距分析
    task_type: review
    priority: P1
    params_schema:
      target_markets: {type: "list[enum]", min: 1, max: 10}   # CE/FCC/radio/airworthiness
      standard_versions: {type: "dict"}
      evidence_pack_ref: {type: "mcp_ref"}
    context_refs:
      - "mcp://M-16/compliance/standards?markets=${target_markets}&versions=${standard_versions}"
      - "mcp://M-04/plm/evidence-packs/${evidence_pack_ref}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [target_markets, standard_versions, evidence_pack_ref], out: [standard_rows, evidence_rows], retry: 2, ckpt: false}
      - {id: s2, type: cert_gap_analysis, uses: domain.cert_gap_analysis, in: [standard_rows, evidence_rows], out: [gap_matrix_json], retry: 1, ckpt: "per standard"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [gap_matrix_json], out: [gap_report_md, retest_suggestions], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [gap_matrix_json, gap_report_md, retest_suggestions], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [inapp]}
    clearance: L2
    domains: [verification]
    checkpoint: "按标准检查点；证据过期提示更新，不默认有效"

  - id: US-450
    title: 测试报告自动生成
    task_type: doc
    priority: P0
    params_schema:
      test_export_uri: {type: "s3_uri"}
      defect_export_uri: {type: "s3_uri"}
      environment_info: {type: "dict"}
      template: {type: "enum", default: standard_test_report}
      output_formats: {type: "list[enum]", default: [docx, pdf, json]}
    context_refs:
      - "mcp://M-12/testmgmt/export?uri=${test_export_uri}"
      - "mcp://M-11/tickets/defects?uri=${defect_export_uri}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [test_export_uri, defect_export_uri, environment_info], out: [test_rows, defect_rows], retry: 2, ckpt: false}
      - {id: s2, type: test_report_gen, uses: domain.test_report_gen, in: [test_rows, defect_rows, environment_info, template], out: [report_md, report_json, anomalies], retry: 1, ckpt: "per chapter"}
      - {id: s3, type: doc_transform, uses: common.doc_transform, needs: [s2], in: [report_md, output_formats], out: [docx_ref, pdf_ref], retry: 2, ckpt: true}
      - {id: s4, type: code_run, uses: domain.report_reconcile, needs: [s2], in: [report_json, test_rows], out: [reconcile_report], retry: 1, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s3, s4], in: [docx_ref, pdf_ref, report_json, reconcile_report], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed, artifact.ready], channels: [im, inapp]}
    clearance: L2
    domains: [verification]
    checkpoint: "按章节检查点；未执行项与原因显式列出，不虚报通过率；数字可追溯源记录"

  - id: US-451
    title: 缺陷聚类与质量趋势
    task_type: data
    priority: P1
    params_schema:
      defect_query: {type: "mcp_ref"}
      versions: {type: "list[str]", min: 1, max: 20}
      risk_threshold: {type: float, default: 0.1}
    context_refs:
      - "mcp://M-11/tickets/defects?query=${defect_query}&redact_customer=true"
      - "mcp://M-04/plm/releases?versions=${versions}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [defect_query, versions], out: [defect_rows, release_meta], retry: 2, ckpt: false}
      - {id: s2, type: defect_trend_cluster, uses: domain.defect_trend_cluster, in: [defect_rows, release_meta, risk_threshold], out: [cluster_json, trend_json], retry: 1, ckpt: false}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [trend_json], out: [quality_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [cluster_json, trend_json, quality_report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [verification]
    checkpoint: "无需检查点；客户标识脱敏后方可落产物"

  - id: US-452
    title: 外场数据脱敏与地理信息合规
    task_type: data
    priority: P0
    params_schema:
      field_data_refs: {type: "list[FieldDataRef]", min: 1, max: 1000}
      rules: {type: "list[enum]", default: [geo_grid, face_blur, plate_blur, restricted_area]}
      restricted_areas_ref: {type: "mcp_ref"}
      target_classification: {type: "enum", default: internal}
    context_refs:
      - "mcp://M-19/field-data?refs=${field_data_refs}&mount=ro"
      - "mcp://M-19/maps/restricted-areas?ref=${restricted_areas_ref}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [field_data_refs, restricted_areas_ref], out: [field_manifest, restricted_areas], retry: 2, ckpt: false}
      - {id: s2, type: geo_desensitize, uses: domain.geo_desensitize, in: [field_manifest, rules, restricted_areas], out: [desensitized_manifest, desensitize_log, evidence_json], retry: 1, ckpt: "per file shard"}
      - {id: s3, type: code_run, uses: domain.desense_verify, needs: [s2], in: [desensitized_manifest, evidence_json], out: [spotcheck_report, compliance_report], retry: 1, ckpt: true}
      - {id: s4, type: approval_gate, uses: common.approval_gate, needs: [s3], in: [compliance_report, target_classification], out: [export_approval], retry: 0, ckpt: false}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [desensitized_manifest, compliance_report, export_approval], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]            # 出域前必经 approval_gate + DEX 审计
    notification: {events: [task.succeeded, task.failed, approval.required, gate.blocked], channels: [im, inapp]}
    clearance: L3
    domains: [verification]
    checkpoint: "按文件分片检查点；坐标不可反推；证据包含规则版本/时间/操作者/哈希"

  - id: US-453
    title: 回归集健康度评估
    task_type: data
    priority: P2
    params_schema:
      case_lib_ref: {type: "mcp_ref"}
      execution_history_days: {type: int, default: 180}
      redundancy_threshold: {type: float, default: 0.85}
    context_refs:
      - "mcp://M-12/testmgmt/cases?ref=${case_lib_ref}"
      - "mcp://M-12/testmgmt/results?days=${execution_history_days}"
      - "mcp://M-04/plm/requirements?coverage=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [case_lib_ref, execution_history_days], out: [cases, history, requirement_map], retry: 2, ckpt: false}
      - {id: s2, type: regression_health, uses: domain.regression_health, in: [cases, history, requirement_map, redundancy_threshold], out: [health_json, coverage_gaps, redundancy_list], retry: 1, ckpt: false}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [health_json, coverage_gaps], out: [optimization_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [health_json, coverage_gaps, redundancy_list, optimization_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [verification]
    checkpoint: "无需检查点；建议删除项附理由与影响评估，不直接删除"
```

### 1.5 支撑域（US-454..US-466）

```yaml
workflows:
  - id: US-454
    title: 专利检索与新颖性初筛
    task_type: review
    priority: P1
    params_schema:
      disclosure_points_uri: {type: "s3_uri"}
      keywords: {type: "list[str]", max: 50}
      top_k: {type: int, default: 20, le: 50}
      scope: {type: "enum", default: internal_plus_licensed}
    context_refs:
      - "mcp://M-09/patent/internal?scope=${scope}&ro=true"
      - "mcp://M-09/patent/licensed-mirror?query=${keywords}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [disclosure_points_uri, keywords], out: [disclosure, patent_candidates], retry: 2, ckpt: false}
      - {id: s2, type: patent_search, uses: domain.patent_search, in: [disclosure, patent_candidates, top_k], out: [similar_patents_jsonl], retry: 1, ckpt: "per chapter"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [similar_patents_jsonl, disclosure], out: [novelty_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [similar_patents_jsonl, novelty_report_md], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [support]
    checkpoint: "按章节检查点；结果为空须写明检索范围与时间，不宣称绝对新颖；未公开专利标「不可见」"

  - id: US-455
    title: FTO 风险检索清单
    task_type: review
    priority: P2
    params_schema:
      feature_decomposition: {type: "list[FeatureRef]", min: 1, max: 100}
      target_markets: {type: "list[enum]", min: 1, max: 10}
      jurisdiction_filter: {type: "dict", default: {US: active_only}}
    context_refs:
      - "mcp://M-09/patent/licensed-mirror?markets=${target_markets}"
      - "mcp://M-16/compliance/legal-status?markets=${target_markets}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [feature_decomposition, target_markets, jurisdiction_filter], out: [features, patents], retry: 2, ckpt: false}
      - {id: s2, type: fto_analysis, uses: domain.fto_analysis, in: [features, patents, jurisdiction_filter], out: [risk_matrix_json, claims_map, legal_flags], retry: 1, ckpt: "per feature"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [risk_matrix_json, claims_map], out: [fto_report_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [risk_matrix_json, fto_report_md, legal_flags], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [support]
    checkpoint: "按技术特征检查点；无法判断侵权列「需法务判断」，平台不下法律结论"

  - id: US-456
    title: 技术文档多语言初稿
    task_type: doc
    priority: P1
    params_schema:
      source_docs: {type: "list[SourceRef]", min: 1, max: 20}
      target_languages: {type: "list[str]", min: 1, max: 30}
      glossary_uri: {type: "s3_uri"}
      preserve_structure: {type: bool, default: true}
    context_refs:
      - "mcp://M-10/wiki/technical-docs?mount=ro"
      - "mcp://M-13/tms/glossary?uri=${glossary_uri}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [source_docs, glossary_uri], out: [doc_texts, glossary, structure], retry: 2, ckpt: false}
      - {id: s2, type: doc_multilang, uses: domain.doc_multilang, in: [doc_texts, target_languages, glossary, structure], out: [translations_json, term_report], retry: 1, ckpt: "per language"}
      - {id: s3, type: doc_transform, uses: common.doc_transform, needs: [s2], in: [translations_json], out: [docx_refs], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s2, s3], in: [translations_json, term_report, docx_refs], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [support]
    checkpoint: "按章节/语言检查点；术语表中指定译法全文统一；未发布参数按 L2 禁外发"

  - id: US-457
    title: 用户手册按机型裁剪
    task_type: doc
    priority: P2
    params_schema:
      master_manual_uri: {type: "s3_uri"}
      models: {type: "list[str]", min: 1, max: 50}
      capability_matrix_ref: {type: "mcp_ref"}
      regions: {type: "list[enum]", max: 20}
    context_refs:
      - "mcp://M-10/wiki/master-manuals?uri=${master_manual_uri}"
      - "mcp://M-04/plm/product-capability?ref=${capability_matrix_ref}"
      - "mcp://M-16/compliance/regional-requirements?regions=${regions}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [master_manual_uri, capability_matrix_ref, regions], out: [master_doc, capability, regional_rules], retry: 2, ckpt: false}
      - {id: s2, type: manual_variant_trim, uses: domain.manual_variant_trim, in: [master_doc, capability, models], out: [variant_docs_json, trim_log], retry: 1, ckpt: "per model"}
      - {id: s3, type: code_run, uses: domain.link_integrity_check, needs: [s2], in: [variant_docs_json], out: [broken_links], retry: 1, ckpt: true}
      - {id: s4, type: doc_transform, uses: common.doc_transform, needs: [s2, s3], in: [variant_docs_json, regional_rules], out: [pdf_refs], retry: 2, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s4], in: [pdf_refs, trim_log, broken_links], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L1
    domains: [support]
    checkpoint: "按机型检查点；断链给修复建议；按地区自动附加合规声明"

  - id: US-458
    title: 里程碑风险扫描
    task_type: data
    priority: P1
    params_schema:
      project_ids: {type: "list[str]", min: 1, max: 100}
      as_of: {type: "date", default: today}
      risk_windows_days: {type: int, default: 30}
    context_refs:
      - "mcp://M-06/project-system/milestones?projects=${project_ids}"
      - "mcp://M-11/tickets?projects=${project_ids}&status=open"
      - "mcp://M-04/plm/dependencies?projects=${project_ids}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [project_ids, as_of], out: [milestones, tickets, dependencies], retry: 2, ckpt: false}
      - {id: s2, type: milestone_risk_scan, uses: domain.milestone_risk_scan, in: [milestones, tickets, dependencies, risk_windows_days], out: [risk_json, missing_sources], retry: 1, ckpt: false}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [risk_json], out: [meeting_material_md], retry: 2, ckpt: true}
      - {id: s4, type: doc_transform, uses: common.doc_transform, needs: [s3], in: [meeting_material_md], out: [docx_ref], retry: 2, ckpt: true}
      - {id: s5, type: artifact_collect, uses: common.artifact_collect, needs: [s3, s4], in: [risk_json, meeting_material_md, docx_ref, missing_sources], out: [manifest], retry: 2, ckpt: false}
      - {id: s6, type: notify, uses: common.notify, needs: [s5], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]
    notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
    clearance: L2
    domains: [support]
    checkpoint: "无需检查点；数据不足时列出缺失源，不编造进度"

  - id: US-459
    title: 代码仓库权限最小化审计
    task_type: review
    priority: P0
    params_schema:
      repositories: {type: "list[RepoRef]", min: 1, max: 2000}
      employee_snapshot_ref: {type: "mcp_ref"}
      check: {type: "list[enum]", default: [over_grant, departed, cross_project, public_l2]}
    context_refs:
      - "mcp://M-14/iam/users?snapshot=${employee_snapshot_ref}&ro=true"
      - "mcp://M-01/git/permissions?repos=${repositories}&meta_only=true"
      - "mcp://M-03/artifacts/permissions?repos=${repositories}"
      - "mcp://M-06/cmdb/repos?ids=${repositories}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [repositories, employee_snapshot_ref], out: [iam_rows, repo_permissions], retry: 2, ckpt: false}
      - {id: s2, type: repo_permission_audit, uses: domain.repo_permission_audit, in: [iam_rows, repo_permissions, check], out: [permission_findings_jsonl], retry: 1, ckpt: "per system shard"}
      - {id: s3, type: code_run, uses: domain.permission_summary, needs: [s2], in: [permission_findings_jsonl], out: [risk_report_md, remediation_json], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [risk_report_md, remediation_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, inapp]}
    clearance: L2
    domains: [support]
    checkpoint: "按系统分片检查点；只读权限元数据，不含仓库代码内容"

  - id: US-460
    title: 敏感信息外发扫描（权重/源码）
    task_type: review
    priority: P0
    params_schema:
      time_window_hours: {type: int, default: 24, le: 168}
      event_sources: {type: "list[enum]", default: [dlp, siem]}
      fingerprint_refs: {type: "list[str]", max: 1000}
      block_on_l3: {type: bool, default: true}
    context_refs:
      - "mcp://M-15/dlp/events?hours=${time_window_hours}&redact_content=true"
      - "mcp://M-15/siem/events?hours=${time_window_hours}"
      - "mcp://M-03/artifacts/fingerprints?refs=${fingerprint_refs}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [event_sources, time_window_hours, fingerprint_refs], out: [dlp_events, siem_events, fingerprints], retry: 2, ckpt: false}
      - {id: s2, type: dlp_exfil_scan, uses: domain.dlp_exfil_scan, in: [dlp_events, siem_events, fingerprints], out: [incidents_jsonl, false_positive_candidates], retry: 1, ckpt: "per hour"}
      - {id: s3, type: approval_gate, uses: common.approval_gate, needs: [s2], in: [incidents_jsonl, block_on_l3], out: [block_actions], retry: 0, ckpt: false}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s2, s3], in: [incidents_jsonl, block_actions, false_positive_candidates], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, webhook]              # 高危事件实时告警安全值班
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, email, inapp]}
    clearance: L3
    domains: [support]
    checkpoint: "按小时分片检查点；只留哈希与元数据，不读被扫描文件原文；正常域内提交不误报"

  - id: US-461
    title: 标注规范一致性抽检
    task_type: data
    priority: P1
    params_schema:
      batch_id: {type: str}
      spec_doc_uri: {type: "s3_uri"}
      sample_size: {type: int, default: 500}
      category_threshold: {type: float, default: 0.80}
    context_refs:
      - "mcp://M-06/label-platform/batches/${batch_id}/samples?mount=ro"
      - "mcp://M-10/wiki/label-specs?uri=${spec_doc_uri}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [batch_id, spec_doc_uri], out: [sample_refs, spec], retry: 2, ckpt: false}
      - {id: s2, type: label_spec_conformance, uses: domain.label_spec_conformance, in: [sample_refs, spec, sample_size], out: [conformance_jsonl, ambiguous_spec_items], retry: 1, ckpt: "per batch"}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [conformance_jsonl, category_threshold], out: [training_points_md, example_errors], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s2, s3], in: [conformance_jsonl, training_points_md, ambiguous_spec_items], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L3
    domains: [support, algorithm]
    checkpoint: "按批次检查点；规范歧义列「规范待修订」，不归咎标注员"

  - id: US-462
    title: 标注任务派单与质检汇总
    task_type: data
    priority: P1
    params_schema:
      batches: {type: "list[str]", min: 1, max: 200}
      annotators_ref: {type: "mcp_ref"}
      skill_requirements: {type: "dict"}
      quality_weight: {type: float, default: 0.6}
    context_refs:
      - "mcp://M-06/label-platform/batches?ids=${batches}"
      - "mcp://M-14/iam/annotator-profiles?ref=${annotators_ref}&ro=true"
      - "mcp://M-06/label-platform/quality-history?days=90"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [batches, annotators_ref], out: [batch_meta, annotator_profiles, quality_history], retry: 2, ckpt: false}
      - {id: s2, type: label_dispatch_plan, uses: domain.label_dispatch_plan, in: [batch_meta, annotator_profiles, quality_history, skill_requirements, quality_weight], out: [dispatch_plan_json, review_assignments], retry: 1, ckpt: false}
      - {id: s3, type: artifact_collect, uses: common.artifact_collect, needs: [s2], in: [dispatch_plan_json, review_assignments], out: [manifest], retry: 2, ckpt: false}
      - {id: s4, type: notify, uses: common.notify, needs: [s3], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console, file_sync]             # 派单回写标注平台为 P1 受控写
    notification: {events: [task.succeeded, task.failed], channels: [im, inapp]}
    clearance: L3
    domains: [support]
    checkpoint: "无需检查点；L3 派单仅项目组可见并写访问审计；低质量标注员降权并安排复核"

  - id: US-463
    title: 跨项目经验检索与复用建议
    task_type: review
    priority: P2
    params_schema:
      query_text: {type: str, max: 8000}
      top_k: {type: int, default: 5, le: 20}
      allowed_projects: {type: "list[str]", default: []}   # 由 clearance 收敛
    context_refs:
      - "mcp://M-10/wiki/retrospectives?acl_filtered=true"
      - "mcp://M-04/plm/projects?readable=true"
      - "mcp://M-11/tickets/knowledge?acl_filtered=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [query_text, allowed_projects], out: [candidate_docs], retry: 2, ckpt: false}
      - {id: s2, type: knowledge_reuse_search, uses: domain.knowledge_reuse_search, in: [query_text, candidate_docs, top_k], out: [experiences_json, weak_matches], retry: 1, ckpt: false}
      - {id: s3, type: llm_infer, uses: common.llm_infer, needs: [s2], in: [experiences_json], out: [reuse_suggestions_md], retry: 2, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [experiences_json, reuse_suggestions_md, weak_matches], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [support]
    checkpoint: "无需检查点；无权限条目完全不返回；低置信度标「弱相关」"

  - id: US-464
    title: 实体清单与受限技术比对
    task_type: data
    priority: P0
    params_schema:
      suppliers_uri: {type: "s3_uri"}
      bom_vendors_uris: {type: "list[s3_uri]", max: 50}
      oss_dependencies_uri: {type: "s3_uri"}
      control_list_version: {type: "mcp_ref"}
    context_refs:
      - "mcp://M-16/compliance/entity-list?version=${control_list_version}"
      - "mcp://M-16/compliance/controlled-tech?version=${control_list_version}"
      - "mcp://M-03/artifacts/oss-dependencies?uri=${oss_dependencies_uri}"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [suppliers_uri, bom_vendors_uris, oss_dependencies_uri, control_list_version], out: [suppliers, vendors, oss_deps, control_lists], retry: 2, ckpt: false}
      - {id: s2, type: entity_list_screen, uses: domain.entity_list_screen, in: [suppliers, vendors, oss_deps, control_lists], out: [screen_results_jsonl], retry: 1, ckpt: "per list shard"}
      - {id: s3, type: code_run, uses: domain.export_disposition, needs: [s2], in: [screen_results_jsonl], out: [hit_report_md, disposition_json], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [hit_report_md, disposition_json], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed, gate.blocked], channels: [im, email, inapp]}
    clearance: L3
    domains: [support]
    checkpoint: "按清单分片检查点；记录目录版本与比对时间；命中项仅合规团队可见"

  - id: US-465
    title: 涉密项目专属租户任务隔离
    task_type: review
    priority: P0
    params_schema:
      classified_project: {type: "str"}
      workload_ref: {type: "mcp_ref"}            # 具体作业模板（评测/构建/报告）
      dual_approval_refs: {type: "list[uid]", min: 2, max: 2}
      export_request: {type: bool, default: false}
    context_refs:
      - "mcp://M-14/iam/clearance?project=${classified_project}&classified=true"
      - "mcp://M-01/git/classified/${classified_project}?isolated=true"
      - "mcp://M-20/hsm/classified-partition?ref_only=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [classified_project, dual_approval_refs], out: [clearance_proof, tenant_policy], retry: 1, ckpt: false}
      - {id: s2, type: approval_gate, uses: common.approval_gate, in: [clearance_proof, dual_approval_refs], out: [dual_approval_token], retry: 0, ckpt: false}
      - {id: s3, type: classified_isolate, uses: domain.classified_isolate, needs: [s1, s2], in: [tenant_policy, workload_ref, dual_approval_token], out: [isolation_proof, workload_result], retry: 1, ckpt: "per task step"}
      - {id: s4, type: code_run, uses: domain.isolation_verify, needs: [s3], in: [isolation_proof], out: [isolation_report], retry: 1, ckpt: true}
      - {id: s5, type: approval_gate, uses: common.approval_gate, needs: [s4], in: [workload_result, export_request], out: [download_approval], retry: 0, ckpt: false}
      - {id: s6, type: artifact_collect, uses: common.artifact_collect, needs: [s5], in: [workload_result, isolation_report, download_approval], out: [manifest], retry: 1, ckpt: false}
      - {id: s7, type: notify, uses: common.notify, needs: [s6], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]                       # 产物默认不可下载；导出双人授权+水印
    notification: {events: [task.succeeded, task.failed, approval.required, gate.blocked], channels: [inapp, email]}
    clearance: L4
    domains: [classified]
    checkpoint: "按任务步骤检查点；仅 classified=true 节点池；无公网；镜像/存储/KMS/审计独立"

  - id: US-466
    title: 代码资产复用登记与台账
    task_type: data
    priority: P2
    params_schema:
      repositories: {type: "list[RepoRef]", min: 1, max: 2000}
      artifact_projects: {type: "list[str]", max: 500}
      orphan_months: {type: int, default: 12}
      include_ownership: {type: bool, default: true}
    context_refs:
      - "mcp://M-01/git/org/repos?ids=${repositories}&meta_only=true"
      - "mcp://M-03/artifacts/projects?ids=${artifact_projects}&meta_only=true"
      - "mcp://M-04/plm/component-ownership?ro=true"
    steps:
      - {id: s1, type: fetch_context, uses: common.fetch_context, in: [repositories, artifact_projects], out: [repo_metadata, artifact_metadata, ownership], retry: 2, ckpt: false}
      - {id: s2, type: repo_asset_ledger, uses: domain.repo_asset_ledger, in: [repo_metadata, artifact_metadata, ownership, orphan_months], out: [asset_graph_json, orphan_candidates], retry: 1, ckpt: "per org shard"}
      - {id: s3, type: code_run, uses: domain.ledger_summary, needs: [s2], in: [asset_graph_json, orphan_candidates], out: [ledger_report_md, reuse_graph_json], retry: 1, ckpt: true}
      - {id: s4, type: artifact_collect, uses: common.artifact_collect, needs: [s3], in: [ledger_report_md, reuse_graph_json, orphan_candidates], out: [manifest], retry: 2, ckpt: false}
      - {id: s5, type: notify, uses: common.notify, needs: [s4], in: [manifest], out: [], retry: 2, ckpt: false}
    distribution: [console]
    notification: {events: [task.succeeded, task.failed], channels: [inapp]}
    clearance: L2
    domains: [support]
    checkpoint: "按组织分片检查点；只读元数据；12 个月无提交且无依赖列「疑似孤儿仓」"
```

---

## 2. 共性抽象

### 2.1 通用步骤库（12 步）的实现契约

| 步骤 | 输入 | 输出 | 幂等/失败语义 | 共享实现要点 |
|---|---|---|---|---|
| `common.fetch_context` | `context_refs[]`、`task_id`、`owner_uid` | `ctx_bundle`、`ref_manifest` | 幂等；连接器不可用→快照降级，仍失败为可重试 | 网关按 `data_domain` 路由；用户凭据三重绑定；结果裁剪到 `max_result_bytes`；只返回引用/元数据 |
| `common.git_clone` | `repo{url,ref}` | `workspace` | 同 (repo,ref) 幂等 | JIT scoped token，TTL≤任务时长；只读浅克隆；禁 push；结束吊销 |
| `common.git_push` | `patches`、`DistributionTarget` | `commit_sha`/`mr_url` | `distribution_id` 幂等；非快进→`conflict_mr` | distributor 服务端代理；owner 三重绑定；绝不 force-push；push 前校验 repo/branch scope |
| `common.mcp_call` | `server`、`tool`、`args`、`cred_ref` | `tool_result` | 可重试（上游 5xx/超时）；审计 fail-closed | `tool_uid` 哈希钉住；参数级约束；`[UNTRUSTED_CONTENT]` 标记；不转发入站 Authorization |
| `common.llm_infer` | `model_alias`、`messages/片段`、`budget` | `completion`、`tokens` | 可重试；超预算失败 | 只经 model-gateway；域内端点；上下文限额；脱敏；token 计量写 UsageRepo |
| `common.code_run` | `command`（白名单）、`workspace` | `stdout/stderr/exit`、`artifacts` | exit 0/1/2/75/76 语义；75 不耗重试 | gVisor、非 root、只读根、seccomp、资源限额；命令前缀白名单 |
| `common.doc_transform` | `sources`、`formats`、`watermark` | `docx/pdf/...` | 可重试 | 集群内 mTLS；禁宏；大小/页数上限；病毒扫描；不持久化原文 |
| `common.data_query` | `sql/catalog query`、`limits` | `rows`/`result_uri` | 可重试；超时失败 | 只读副本；强制 LIMIT；statement_timeout；行/列上限；列级脱敏 |
| `common.file_sync` | `artifacts`、`path_prefix` | `file_uris` | 幂等；跨前缀拒绝 | 前缀必须含 owner uid；配额；共享链接默认关闭；下载审计 |
| `common.notify` | `uid`、`event`、`summary`、`deeplink` | 投递回执 | 可重试；去重键 (uid,event,task) | 只发 owner；只发摘要+深链；禁原始数据；IM/邮件/站内 |
| `common.approval_gate` | `action`、`args_hash`、`approvers` | `approval_token` | 审批过期/参数变化即失效 | L2 审批令牌（exp≤300s）；L3/L4 双人；审批不入沙箱，控制台换取 |
| `common.artifact_collect` | `artifacts[]`、`classification` | `manifest{name,uri,size,sha256}` | 幂等；DLP 命中即阻断 | 落 `tidal-artifacts/<tenant>/<task>/`；manifest 记输入哈希与版本；L3 默认不可下载 |

### 2.2 共性工作流模式（8 个）

| 模式 | 骨架 | 解决的问题 | 覆盖故事（示例） |
|---|---|---|---|
| **P-A 引用式采集与快照降级** | `fetch_context/git_clone/mcp_call → ref_manifest` | 数据不随任务走；连接器不可用仍可跑 | 全部 66 条（s1 均为采集类；仅 US-405 以 `mcp_call` 取被控对象模型） |
| **P-B 矩阵扇出与分片检查点** | `expand → fanout(handler) ckpt per unit → aggregate` | 大批量可中断、抢占后可恢复、仅重跑失败项 | 401、402、404、408、409、413、414、415、420、422、423、424、425、428、431、435、436、438、439、440、441、442、445、448、452、459、460、466 |
| **P-C 域内执行、结论产物（L3 四不）** | `code_run/handler → artifact_collect(classification)` | 权重/原图/坐标/图纸不进产物、日志、prompt | 401–404、407、408、414、428、448、452、460、461、462、464、465 |
| **P-D 合规门禁前置** | `clearance 校验 → DLP → export_eligibility → approval_gate` | 出口管制/密级/权限在路径上，不是事后 | 407、410、441、448、452、459、460、464、465 |
| **P-E 受控写回** | `patch → code_run 自检 → approval_gate → git_push(MR)` | 生成物不直推主干；可回滚可审计 | 407、412、416、419、422、426、430、432、444、456、457、462 |
| **P-F 结论分发与按 owner 通知** | `artifact_collect → notify(owner) → console/file_sync` | 夜间跑完，早上消费；不泄露给非 owner | 全部 66 条（distribution 至少 console，通知按 owner） |
| **P-G 生成→自检→回归→汇总** | `gen → code_run self-check → regression → summarize` | 生成类任务必须自证可运行，不静默成功 | 406、412、416、421、422、426、430、432、446、450、456、457 |
| **P-H 周期订阅与父子任务** | `cron/parent → child shards → parent aggregate → retry failed only` | 夜间全量、定期扫描、万级扇出不阻塞 | 408、411、415、425、459、460、464、466 |

组合规律：一条故事通常 = `P-A + (P-B|P-G) + P-C + P-F`；涉及写回叠加 P-E，
涉及合规资产叠加 P-D，涉及周期/全量叠加 P-H。

### 2.3 上下文引用与参数共性

- **引用而非复制**：`context_refs` 只含 `mcp://`/`s3://`/`files://` 引用；params 中只出现
  `WeightRef`、`DatasetRef`、`ArtifactRef`、`MrRef`，不出现二进制/base64/明文凭据。
- **高频连接器**：M-01 代码托管（固件/软件/算法 review 与影响分析）、M-08 数据平台（算法评测/去重）、
  M-03 制品库（二进制/符号表/patch）、M-04 PLM（硬件 BOM/图纸/需求）、M-16 合规库（出口/标准/许可证）；
  M-05 仿真、M-06 标注、M-07 模型仓库、M-09 专利库、M-19 试飞数据按域绑定。
- **统一参数族**：
  1. 引用族：`*_refs / *_uri / *_snapshot`；
  2. 门禁族：`gate* / threshold / limit / max_*`；
  3. 范围族：`time_window_days / versions / batches / repos / boards`；
  4. 输出族：`output_formats / metrics / languages / dimensions`；
  5. 合规族：`classification / clearance / domains / export_eligibility / mask_*`。
- **禁止项**（边界层拒绝）：`password/secret/api_key/token` 等键；`http(s)://` 外部 URL；
  绝对路径与 `..`；覆盖租户前缀的路径；超过上限的矩阵/分片。

### 2.4 分发、通知与 clearance 共性矩阵

| 任务性质 | distribution | 典型通知事件 | clearance |
|---|---|---|---|
| 纯分析/评测/扫描（只读） | `console` | `task.succeeded/failed`、`gate.blocked` | L2 或 L3 |
| 生成 patch/脚本/文档 | `console + git_push(MR)` 或 `+ file_sync` | `approval.required`、`artifact.ready` | L2（L3 输入时） |
| 报告/清单/台账 | `console + file_sync` | `artifact.ready`、`deadline.reminder` | L1/L2 |
| 脱敏后出域 | `console + file_sync`（经 DEX） | `approval.required`、`gate.blocked` | L3（产物降级 L1/L2） |
| 安全事件/外发阻断 | `console + webhook` | `gate.blocked`（im+email） | L3 |
| 涉密任务 | `console`（默认不可下载） | `approval.required`、全程审计 | L4 |

### 2.5 检查点、重试与幂等策略（全 workflow 统一）

- **检查点单位**：权重×评测集、数据集、场景分片、参数组、板型/芯片×板型×配置、仓库、目录分片、
  批次、架次、小时、文件分片。检查点 blob 带 `input_hash + handler_version`，恢复时校验不一致即从头。
- **重试**：`fetch_context/mcp_call/llm_infer/notify/artifact_collect` max=2 指数退避；
  `code_run/handler` max=1（避免重复副作用）；`approval_gate` max=0；
  `exit 75`（已检查点排水）不计重试预算。
- **幂等键**：commit SHA、权重哈希、MR id、BOM 版本、清单版本、`distribution_id`、`idempotency_key`。
- **批量**：父任务只汇总；子任务独立状态；支持「仅重跑失败项」；超配额显示排队预估，不直接拒绝。

### 2.6 与 大型科技制造企业 工作流引擎的共享面

- 共享：WorkflowDef/StepDef schema、12 个通用步骤、`artifact_collect` 的 manifest 契约、
  distributor 的 `git_push/file_sync/webhook`、notifier 的按 uid 通知、vault 凭据三重绑定、审计哈希链。
- 差异（研发类专属）：clearance 增加 L3/L4 与 `domains`；context_refs 以模型仓库/仿真/标注/PLM/
  专利/试飞为主；产物强制「结论化」；领域 handler 数量大（64 个）；合规门禁（出口/实体清单/DLP）
  为 P0 一等步骤，而不是可选增强。

---

## 3. 领域专属 handler 清单（主 handler 64 个 + 表内辅助 18 个）

> 约定：handler 实现 `Handler.run(ctx, params)`，只经 `ctx.objects/mcp/llm/artifacts/checkpoint`
> 访问外部；纯计算部分应可单测。输入/输出中的 `*Ref` 均为引用，不含原始敏感内容。
> 两个故事共用同一 handler：`firmware_build_matrix`（415/425）、`crash_cluster`（423/431，`mode` 区分）。

### 3.1 算法域 handler（14）

| # | handler | 输入 → 输出 | 实现要点 | 覆盖 US |
|---|---|---|---|---|
| H01 | `verify_ref_hash` | `ref_manifest` → `verified_refs/failed_refs` | 只读元数据比对哈希；不一致组合标 FAILED 且不加载 | 401 |
| H02 | `model_eval` | 权重引用×评测集 → `metrics_jsonl` | 域内端点推理；按组合检查点；产物仅指标+脱敏缩略图+manifest | 401 |
| H03 | `aggregate_eval` | `metrics_jsonl`、gate → `summary/report` | 统一指标口径；FAILED 不入均值；门禁结论置报告首行 | 401 |
| H04 | `slam_replay` | workspace、rosbag、基线 → `ate_rpe_jsonl` | 逐数据集回放；ATE/RPE 对比基线；原始点云/图像不出产物 | 402 |
| H05 | `regression_gate` | `ate_rpe_jsonl`、阈值 → `report/blocked` | 恶化>阈值进「阻断」区；附轨迹叠加图引用 | 402 |
| H06 | `badcase_cluster` | 评测结果、样本索引 → `clusters_json` | 按场景标签聚类；簇≤12；小簇标「样本不足」；无图像二进制 | 403 |
| H07 | `planning_sim` | workspace、场景清单 → `sim_results_jsonl` | 场景独立进程；崩溃记 ERROR 不入分母；场景库按 BU 隔离 | 404 |
| H08 | `sim_aggregate` | 结果、门禁 → `summary/worst10/verdict` | 成功率/碰撞率/超时率；失败原因分类；低门禁给「不建议合入」 | 404 |
| H09 | `control_tune` | 被控对象、参数网格 → `tune_results_jsonl` | 并行仿真；发散组标 UNSTABLE 并止损；输出稳定裕度/阶跃指标 | 405 |
| H10 | `stability_recommend` | 结果、邻域 → `pareto/recommend/bode` | 推荐须在稳定域且≥3 组邻域验证 | 405 |
| H11 | `training_config_audit` | 配置、代码 → `findings_json` | 种子缺失、训练/验证交集、绝对路径；纯静态不执行 | 406 |
| H12 | `weight_path_guard` | 变更文件、权重路径 → `path_audit` | 只校验路径与哈希，不读权重内容；日志无权重字节 | 407 |
| H13 | `algo_mr_review` | MR diff → `findings_jsonl` | 正确性/数值稳定性/张量形状/敏感数据访问；按文件检查点 | 407 |
| H14 | `weight_registry_audit` | 桶清单、分片 → `hash_index_jsonl` | 只读元数据+哈希；分片续跑；已登记/未登记/不一致三类 | 408 |
| H15 | `registry_diff` | 哈希索引、登记表 → `diff_report/pending` | 缺训练配置引用的标「元数据不全」并阻断 | 408 |
| H16 | `quant_prune_eval` | 基线、方案、NPU → `scheme_results_jsonl` | HIL 端侧推理；精度/延迟/内存；方案与权重哈希可追溯 | 409 |
| H17 | `pareto_frontier` | 方案结果、阈值 → `pareto/reject` | 「精度损失-延迟收益」前沿；精度降>阈值标不可接受 | 409 |
| H18 | `citation_check` | 交底书草稿、指标 → `citation_report` | 每个数据点回指输入；发现编造数值即失败 | 410 |
| H19 | `reuse_isolation_scan` | 仓清单、组件登记 → `findings_jsonl` | 未登记复用/跨域数据引用/涉密非冻结基线三类；只读依赖与配置 | 411 |
| H20 | `paper_repro` | 论文要点、数据 schema → `scripts/readme` | 生成可运行骨架；不引入受限内容；阶段检查点 | 412 |
| H21 | `label_quality_audit` | 样本引用、错误类型 → `qc_jsonl` | 漏标/错标/边界；按批次分片；原图不复制 | 413 |
| H22 | `qc_aggregate` | 质检结果 → `qc_report/rework` | 错误率分布；标注员异常高亮并给抽样明细 | 413 |
| H23 | `dataset_privacy_dedup` | 数据清单 → `dedup_pairs/sensitive_hits` | 感知哈希/嵌入相似度；人脸/车牌/坐标检测；只读 | 414 |
| H24 | `compliance_block` | 去重/敏感命中、授权 → `cleaning_plan/blocked` | 未授权批次进阻断区；产物仅计数与哈希 | 414 |

### 3.2 软件域 handler（19）

| # | handler | 输入 → 输出 | 实现要点 | 覆盖 US |
|---|---|---|---|---|
| H25 | `firmware_build_matrix` | workspace、板型/矩阵单元、工具链 → `build_results/artifacts` | 多芯片×板型并行；按单元检查点；环境缺失标「环境问题」；产物带 SHA+工具链+签名 | 415、425 |
| H26 | `misra_delta` | 构建结果、基线 → `new_violations/summary` | 只列新增违规；按板型分组；完整日志走引用 | 415 |
| H27 | `hil_test_gen` | 模块源码、接口 → `tests_patch/hil_notes` | Unity/Ceedling 草案；正常/边界/错误注入；寄存器依赖标「需 HIL」 | 416 |
| H28 | `rtos_trace_analysis` | trace、map → 栈/堆/中断指标 | 栈水位与余量；<15% 标高风险并给最深调用链；map 缺失可读失败 | 417 |
| H29 | `ota_diff_rollback` | 新旧二进制、设备、断电点 → `diff_pkg/logs` | HIL 差分升级+回滚；断电回到旧版；签名失败为预期；密钥不出 HSM | 418 |
| H30 | `ota_verify` | 升级/回滚日志 → `verify_report` | 体积/压缩比/耗时/失败点；区分缺陷与预期拒绝 | 418 |
| H31 | `register_audit_review` | diff、寄存器表 → `findings_jsonl` | 越界/缺屏障/中断内阻塞；动态地址列人工确认 | 419 |
| H32 | `fpga_impl_review` | RTL、约束、License → 时序/资源/CDC | 阶段检查点；WNS/TNS、LUT/BRAM/DSP、违例 Top20；License 不足 QUEUED | 420 |
| H33 | `protocol_conformance_gen` | 规范章节、状态机 → `testcases/coverage` | 每状态进入/退出+≥2 异常迁移；需暗室用例单列 | 421 |
| H34 | `misra_autofix` | 违规、源码 → `patches/manual_list` | 最小 patch；行为等价；控制流变化标人工评审；不可修复明确说明 | 422 |
| H35 | `crash_cluster` | dump/日志、符号 → `clusters/symbol_missing` | `mode=firmware|app`；按相似度聚类；符号不匹配不出错误栈 | 423、431 |
| H36 | `sdk_impact_analysis` | 头文件 diff、下游仓 → `impact/abi_breaks` | 调用点扫描+ABI 变化；无权限仓记跳过数 | 424 |
| H37 | `expand_matrix` | 芯片×板型×配置 → `matrix_cells` | 笛卡尔展开+配额预检；超并发显示排队预估 | 425 |
| H38 | `matrix_summary` | 子任务结果 → `summary/env_failures` | 父任务汇总成功/失败/跳过；环境失败可单独重跑 | 425 |
| H39 | `power_timing_verify` | 电源规格、GPIO、模式 → `test_scripts` | 生成时序脚本；休眠-唤醒各模式；测试台不可用可重试且保留脚本 | 426 |
| H40 | `mobile_compat_scan` | 安装包元数据、机型矩阵 → `findings` | API 级别/权限/屏幕适配静态扫描；不安装不联网 | 427 |
| H41 | `isp_param_regression` | 参数组、样张 → `metrics/comparison` | PSNR/SSIM/ΔE/噪声；按参数组检查点；仅脱敏缩略图 | 428 |
| H42 | `isp_gate` | 指标、阈值 → `regression/report` | 暗部噪声超阈标画质回退并附局部放大引用 | 428 |
| H43 | `contract_compat_check` | 新旧 OpenAPI、SDK 配置、设备协议 → `diff/breaking` | 字段漂移与版本不匹配；破坏性变更列读取方；动态字段单列 | 429 |
| H44 | `sast_triage` | 仓库、依赖、漏洞库 → `findings_jsonl` | SAST/SCA/配置基线；按风险排序；密钥只留指纹 | 430 |
| H45 | `sdk_doc_sync` | API diff、文档仓 → `docs/sample_patches` | 参数表/返回值/示例；内部地址替换占位符；示例须可编译 | 432 |
| H46 | `package_compliance_check` | 安装包、依赖、策略 → 签名/许可证/恶意组件 | 签名主体与有效期；GPL 冲突给替代；过期阻断发布 | 433 |
| H47 | `i18n_key_audit` | 仓库、资源、语言、术语 → `keys/missing/placeholder` | 缺失键与占位符数量匹配；术语表统一；未发布名称按 L2 | 434 |
| H48 | `flaky_triage` | 测试结果、日志 → `flaky/attribution` | 环境/时序/数据/真实缺陷四类；真实断言不隔离；flake 率 | 435 |

### 3.3 硬件域 handler（10）

| # | handler | 输入 → 输出 | 实现要点 | 覆盖 US |
|---|---|---|---|---|
| H49 | `dfm_rule_check` | CAD 清单、规则、工艺 → `findings/annotated` | 壁厚/拔模/圆角/干涉；按零件检查点；产物仅标注截图 | 436 |
| H50 | `pcb_drc_review` | PCB、厂商能力 → `drc_findings` | 间距/线宽/过孔/拼板；引用能力条目；不修改原设计 | 437 |
| H51 | `thermal_sim_review` | 工况、CAD → `thermal_results/snapshots` | 提交热仿真；每工况最高温/热点/裕量；失败保留输入快照 | 438 |
| H52 | `optical_mtf_analysis` | 测试行、指标 → `mtf_stats/anomaly` | MTF50 分布/良率/Cpk；批次一致性下降标偏差最大视场 | 439 |
| H53 | `rf_sweep_review` | RF 工程、参数网格、License → `sweep_results` | HFSS/CST 调度；S11/带宽/增益/方向图；License 计量与排队 | 440 |
| H54 | `bom_compliance_scan` | BOM、规则库 → `component_status` | 出口管制/RoHS/REACH/单一源；按 BOM 分片；记录规则版本 | 441 |
| H55 | `npi_issue_cluster` | 试产问题、MES 缺陷 → `clusters` | 工站/缺陷类型/根因聚类；供应商名 L2、屏蔽价格 | 442 |
| H56 | `drawing_change_impact` | BOM 结构、变更历史 → `impact/data_gaps` | 装配/模具/作业指导书影响；数据缺口显式提示 | 443 |
| H57 | `design_checklist_gen` | 阶段、产品、历史问题 → `checklist/key_items` | ≥5 专业维度且每项有判据；涉密不引用他项目案例 | 444 |
| H58 | `component_lifecycle_scan` | BOM、生命周期库 → `findings` | EOL/NRND/长交期；无替代标高风险；标注数据新鲜度 | 445 |

### 3.4 验证域 handler（8）

| # | handler | 输入 → 输出 | 实现要点 | 覆盖 US |
|---|---|---|---|---|
| H59 | `req_testcase_gen` | 需求、历史用例 → `testcases/coverage/ambiguous` | 每条需求≥1 用例；歧义列待澄清；复用历史用例标来源 | 446 |
| H60 | `reliability_weibull` | 寿命数据、分布、置信 → `fit/mtbf/ci` | Weibull/对数正态；样本不足标置信不足；异常点单列理由 | 447 |
| H61 | `flight_log_analysis` | 架次日志 → `anomaly/time_windows` | 姿态/动力/GPS 跳变/炸机前兆；按架次检查点 | 448 |
| H62 | `geo_reduce` | 异常、精度 → `desensitized/gps_cases` | 坐标降精度/相对化；原始坐标不出验证域 | 448 |
| H63 | `cert_gap_analysis` | 标准、证据 → `gap_matrix` | 已有/缺失/部分；新版增要求标「新增差距」；过期提示 | 449 |
| H64 | `test_report_gen` | 测试结果、缺陷、环境 → `report_md/json` | 范围/环境/通过率/缺陷分布/结论；未执行项显式列出 | 450 |
| H65 | `report_reconcile` | 报告 JSON、源数据 → `reconcile` | 抽查数字与源记录一致；不一致即失败 | 450 |
| H66 | `defect_trend_cluster` | 缺陷、版本 → `cluster/trend` | 版本/模块/严重级别聚类；风险模块关联变更；客户脱敏 | 451 |
| H67 | `geo_desensitize` | 外场数据、规则 → `manifest/log/evidence` | 地理网格/人脸/车牌/禁拍区；抽检 20 帧；证据含版本/时间/操作者/哈希 | 452 |
| H68 | `desense_verify` | 脱敏结果、证据 → `spotcheck/compliance` | 反推校验；坐标不可逆；出域前 approval_gate | 452 |
| H69 | `regression_health` | 用例、历史、需求 → `health/coverage_gaps/redundancy` | 覆盖率/冗余/长期未失败；删除建议附影响评估 | 453 |

### 3.5 支撑域 handler（13）

| # | handler | 输入 → 输出 | 实现要点 | 覆盖 US |
|---|---|---|---|---|
| H70 | `patent_search` | 交底书、候选专利 → `similar_patents` | 内部库+已购镜像；Top20 含相似点/差异点；为空写检索范围；未公开标不可见 | 454 |
| H71 | `fto_analysis` | 技术特征、专利、辖区 → `risk_matrix/claims/legal_flags` | 权利要求比对；仅有效专利；不确定列「需法务判断」，不下结论 | 455 |
| H72 | `doc_multilang` | 文档、语言、术语 → `translations/term_report` | 结构保持；术语统一；按语言检查点；未发布参数按 L2 | 456 |
| H73 | `manual_variant_trim` | 主手册、能力矩阵、机型 → `variants/trim_log` | 按机型裁剪章节；引用完整性；按地区附合规声明 | 457 |
| H74 | `milestone_risk_scan` | 里程碑、工单、依赖 → `risk/missing_sources` | 延期/依赖阻塞/资源冲突；外部依赖给缓冲；缺数据不编造 | 458 |
| H75 | `repo_permission_audit` | IAM、仓库权限、CMDB → `findings` | 过度授权/离职未回收/跨项目越权/公开 L2；只读元数据 | 459 |
| H76 | `dlp_exfil_scan` | DLP/SIEM 事件、指纹 → `incidents/false_positive` | 指纹比对+行为分析；L3 外发触发阻断；正常域内提交不误报；只留哈希 | 460 |
| H77 | `label_spec_conformance` | 样本、规范 → `conformance/ambiguous_spec` | 类别符合率；规范歧义列「待修订」；不归咎标注员 | 461 |
| H78 | `label_dispatch_plan` | 批次、人员画像、历史质量 → `dispatch/review_assignments` | 技能匹配+负载均衡；低质量降权并复核；L3 仅项目组可见 | 462 |
| H79 | `knowledge_reuse_search` | 查询、候选文档、top_k → `experiences/weak` | ACL 过滤（无权限条目不返回）；≥5 条含来源；低置信标弱相关 | 463 |
| H80 | `entity_list_screen` | 供应商/BOM 厂商/OSS、清单 → `screen_results` | 命中/疑似/未命中+依据；记录目录版本；按清单分片 | 464 |
| H81 | `classified_isolate` | 租户策略、作业、双人审批 → `isolation_proof/result` | 仅 classified 节点池；独立存储/KMS/镜像/审计；无公网；全程录屏审计 | 465 |
| H82 | `repo_asset_ledger` | 仓库/制品元数据、所有权 → `asset_graph/orphans` | owner/依赖/被依赖/最近提交；12 月无提交且无依赖标疑似孤儿；按组织分片 | 466 |

辅助 handler（不单独占故事，随主 handler 组合）：`aggregate_eval`、`registry_diff`、`pareto_frontier`、
`citation_check`、`qc_aggregate`、`compliance_block`、`misra_delta`、`ota_verify`、`expand_matrix`、
`matrix_summary`、`isp_gate`、`thermal_margin`、`optical_yield`、`rf_optimum`、`compliance_summary`、
`lifecycle_summary`、`permission_summary`、`export_disposition`、`ledger_summary`、`isolation_verify`、
`report_reconcile`、`desense_verify`、`link_integrity_check`、`geo_reduce`、`release_gate`。
上述辅助 handler 与主 handler 同属 §3 清单的组成部分，按域归并实现，避免 66 条各写一套重复逻辑。

---

## 4. 覆盖率自检（US-401..466）

### 4.1 按域核对

| 域 | 编号区间 | 数量 | 已覆盖 | 对应章节 |
|---|---|---:|---:|---|
| 算法 | US-401..414 | 14 | 14 | §1.1 / §3.1 |
| 软件 | US-415..435 | 21 | 21 | §1.2 / §3.2 |
| 硬件 | US-436..445 | 10 | 10 | §1.3 / §3.3 |
| 验证 | US-446..453 | 8 | 8 | §1.4 / §3.4 |
| 支撑 | US-454..466 | 13 | 13 | §1.5 / §3.5 |
| **合计** | **US-401..466** | **66** | **66** | — |

### 4.2 逐条映射（ID → 主 handler）

- 算法：401 model_eval；402 slam_replay；403 badcase_cluster；404 planning_sim；405 control_tune；
  406 training_config_audit；407 algo_mr_review；408 weight_registry_audit；409 quant_prune_eval；
  410 citation_check（交底书由 llm_infer 生成，查重由 citation_check 校验）；411 reuse_isolation_scan；412 paper_repro；
  413 label_quality_audit；414 dataset_privacy_dedup。
- 软件：415 firmware_build_matrix；416 hil_test_gen；417 rtos_trace_analysis；418 ota_diff_rollback；
  419 register_audit_review；420 fpga_impl_review；421 protocol_conformance_gen；422 misra_autofix；
  423 crash_cluster；424 sdk_impact_analysis；425 firmware_build_matrix（expand_matrix 复合）；426 power_timing_verify；
  427 mobile_compat_scan；428 isp_param_regression；429 contract_compat_check；430 sast_triage；
  431 crash_cluster；432 sdk_doc_sync；433 package_compliance_check；434 i18n_key_audit；435 flaky_triage。
- 硬件：436 dfm_rule_check；437 pcb_drc_review；438 thermal_sim_review；439 optical_mtf_analysis；
  440 rf_sweep_review；441 bom_compliance_scan；442 npi_issue_cluster；443 drawing_change_impact；
  444 design_checklist_gen；445 component_lifecycle_scan。
- 验证：446 req_testcase_gen；447 reliability_weibull；448 flight_log_analysis；449 cert_gap_analysis；
  450 test_report_gen；451 defect_trend_cluster；452 geo_desensitize；453 regression_health。
- 支撑：454 patent_search；455 fto_analysis；456 doc_multilang；457 manual_variant_trim；
  458 milestone_risk_scan；459 repo_permission_audit；460 dlp_exfil_scan；461 label_spec_conformance；
  462 label_dispatch_plan；463 knowledge_reuse_search；464 entity_list_screen；465 classified_isolate；
  466 repo_asset_ledger。

### 4.3 自检断言

1. ID 连续：US-401..US-466 共 66 个，无跳号、无重复。
2. 每条均有：`params_schema`、`context_refs`、非空 `steps`（含 s1 采集与产物步骤）、
   `distribution`、`notification`、`clearance`、`checkpoint`。
3. 每条至少一个 `uses: domain.*` 步骤，且该 handler 在 §3 有登记（US-410 为 `citation_check`，
   交底书正文由 `common.llm_infer` 生成）。
4. P0 故事（16 条）均不含「必须依赖未建成连接器」的硬依赖：`fetch_context` 均声明快照降级路径。
5. L3/L4 故事（401–404、407、408、414、428、448、452、460、461、462、464、465）均含
   「产物只回传结论/脱敏」约束，且 L4 的 US-465 额外含双人 `approval_gate` 与隔离校验。

### 4.4 统计

- 故事覆盖：66/66（100%）。
- 共性模式：8 个（P-A..P-H）；通用步骤：12 个（+ 领域 handler）。
- 领域 handler：主 handler 64 个（去重后；US-415/425 共用 `firmware_build_matrix`，
  US-423/431 共用 `crash_cluster`），辅助/汇总 handler 18 个（§3 表内）；
  另按域归并 11 个汇总/门禁 handler（thermal_margin、optical_yield、rf_optimum、
  compliance_summary、lifecycle_summary、permission_summary、export_disposition、ledger_summary、
  isolation_verify、link_integrity_check、release_gate），具名 handler 合计 93 个
  （与 workflow 中 `uses: domain.*` 去重集合一致），避免逐故事重复实现。
- 分发：`console` 66/66；含 `git_push`（MR）8；含 `file_sync` 12；含 `webhook` 1（US-460）。
- clearance：L1 3 条、L2 41 条、L3 21 条、L4 1 条，合计 66。