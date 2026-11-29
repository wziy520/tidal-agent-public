# 后端 API 完整性与契约对齐复审（2026-11-25）

> 范围：`platform/services/apiserver/**`、`agent-runtime/**`、`platform/tidal/**`、
> `console/tests/contract/api-contract.json` 与 OpenAPI 快照（本轮 owner）。
> 基准：`plans/specs/01a-domain-contract.md` §9/§13、`plans/specs/13-workflow-framework.md` §7、
> `plans/specs/14-product-decisions.md`、`plans/specs/15-review-workbench.md`、
> `console/src/api/*.ts` 与 `console/src/api/types.ts`、`console/src/api/reviewTypes.ts`。
> 方法：枚举 Console 实际调用 → 对照 FastAPI `/api/v1/openapi.json` → 用真实 ASGI app 发请求 →
> 共享 `api-contract.json` 断言响应字段 → 全量/真实 PG 回归。
> 结论：**前端所需端点 100% 存在（61/61 path+method），68 个契约端点 100% 字段对齐；
> 本轮修复 6 类后端缺陷（其中 17 个可执行工作流此前提交必 400）。**

## 1. 端点总览与对齐率

| 指标 | 数值 | 证据 |
|---|---:|---|
| FastAPI OpenAPI 路径 | 103 | `create_app(settings).openapi()["paths"]` |
| Console 去重调用（path+method） | 61 | `console/src/api/*.ts` 静态提取 |
| 后端存在且可路由 | **61 / 61 = 100%** | 路径模板逐条匹配 OpenAPI |
| 共享契约端点 | **68 / 68 = 100%** | `platform/tests/unit/apiserver/test_api_contract_alignment.py`（10 项） |
| 本轮新增契约端点 | 8 | workflows 2、approvals 3、distributions 3 |
| 本轮新增契约 schema | 4 | workflow_catalog_entry、task_approval、distribution_record、扩展 metrics |
| 前端 404 缺口 | **0** | 无 Console 路径缺失 |
| 前端 400 缺口 | **0（本轮修复 17 个工作流提交）** | 见 §3 A1 |

分组核对（全部通过真实 app + 契约断言）：

| 分组 | 端点 | 状态 |
|---|---|---|
| workflows 目录 | `GET /workflows`、`GET /workflows/{id}` | ✅ 150 条（149 故事 + code-review 楔子），params_schema/example/distribution_kinds 完整 |
| subscription | `GET/POST /subscriptions`、`GET/PATCH/DELETE /subscriptions/{id}`、`GET /subscriptions/presets`、`POST /subscriptions/{id}/trigger`、`POST /internal/v1/subscriptions/trigger-due` | ✅ 14 周期预设、owner 隔离、202 触发、服务令牌内部触发 |
| review | `GET /review/queue`、`GET /review/{task_id}`、`POST adopt / reject / adopt-with-edits` | ✅ 分页/风险排序、L3 reviewer 授权、分发回执、驳回重跑 |
| feedback | `GET/POST /tasks/{task_id}/feedback` | ✅ 201/404 语义、owner-only |
| metrics | `GET /metrics/adoption / value / showback` | ✅ 周期校验、角色 scope、showback 管理员 |
| approval 签署 | `GET /tasks/{task_id}/approvals`、`POST .../approve|reject` | ✅ 列表/签署/驳回、CAS 并发、审计 |
| credentials | `GET/POST /credentials`、`DELETE /credentials/{id}`、leases/approval | ✅ vault 未配置时 502 而非静默 |
| PAT | `GET/POST /auth/pats`、`DELETE /auth/pats/{id}`、scope 校验 | ✅ `{token, pat}` 形状、`owner_uid`、9 scope |
| distributions | `GET /tasks/{id}/distributions`、`POST /distributions/{id}/retry`、`GET /distributions/isolation-audit` | ✅ 记录形状、owner scope、隔离审计分页 |
| 任务/产物/上传 | tasks CRUD/events/logs/artifacts/sign/cancel、`/uploads`、`/queue/position/{id}` | ✅ 信封/分页/流式下载 |
| 模板/仪表盘/租户/审计/结算/通知/MCP/调度 | 其余 Console 调用 | ✅ 全部存在且契约一致 |

> 说明：`/healthz`、`/metrics`、SCIM、`/mcp/tidal` JSON-RPC 按设计绕过业务信封，未计入。

## 2. 关键契约事实（本轮复核）

- 统一信封 `{success,data,error,meta}` 由 `EnvelopeMiddleware` 对裸响应补齐；逐个端点实测无裸 JSON 泄漏。
- 分页 `meta{total,page,limit}` 在 tasks/templates/usage/audit/settlements/review/workflows/isolation 一致；
  Console 的 `getPage` 自动翻页与后端 `limit` 上限匹配（usage 1000、review 500、settlements 500、workflows 200）。
- 任务提交：顶层 `workflow_id` / `template_id` 二选一；`batch{items|matrix}` 展开；`clearance/data_level` 只能上调；
  `workflow_id` 提交按 WorkflowDef `params_schema` 校验，模板路径用显式 legacy 适配器。
- 审核：`review_state/adopted_at/distribution/distribution_receipt` 均在 queue/detail/adopt 响应中；
  L3 采纳必须独立 reviewer（owner 403 `REVIEWER_REQUIRED`）。
- 审批：`signed_by_me/can_sign` 由服务端按当前 principal 计算；批准/驳回写审计并持久化（PG `0016_task_approvals`）。
- 订阅：`workflow_id` 未知时 400（fail-closed）；task_type 从 catalog 派生；owner 隔离。
- OpenAPI 快照：`test_openapi_snapshot_matches_console_mock` 逐字段比对 `console/src/mocks/openapi.json`，
  本轮无路由漂移；快照与生成文档一致。

## 3. 本轮修复（6 类）

### A1｜工作流裸分发目标提交必 400（17 个定义）
- 现象：22 个 WorkflowDef 只声明 `git_push`/`file_sync` bare kind，`validate_submission` 要求提交方
  逐字段填 host/repo/branch/path_prefix，导致目录 `example_params` 直接提交 400；
  Console 工作流向导默认参数无法选中这些故事。
- 修复：`platform/tidal/distribution.py` 新增 `repo_coordinates_from_params` 与
  `infer_distribution_target`；`template_support.WorkflowCatalog._resolve_distribution` 与
  `agent-runtime/tidal_runtime/workflow_validation.resolve_distribution_targets` 共用：
  - `git_push` → 从 `repo_url/repo{url,ref}/mr_ref.repo/doc_repo/rtl_repo` 推导 host/repo/branch，
    强制 `create_mr=true`（Q4 MR-only 默认）；
  - `file_sync` → 从 `path_prefix/output_prefix/target_prefix/output_path` 取前缀，
    缺省 `adopted/{workflow_id}`（仍做路径穿越校验）；
  - `webhook` → 仅接受显式 `webhook_url`，不可推断则 fail-closed。
- 效果：示例参数可直接提交的工作流 **128/150 → 145/150**；失败集从 22 降到 5，
  且剩余 5 个是必须由租户提供目标的定义（US-412/416/422/426 代码仓、US-460 webhook），
  错误信息明确，不再是无字段可填的 400。
- 测试：`test_bare_file_sync_defaults_to_adoption_prefix`、`test_bare_git_push_defaults_to_mr_from_repo_params`、
  `test_bare_distribution_kind_requires_details_when_not_inferable`；e2e `test_us407_...defaults_to_mr`。

### A2｜`code-review-mr` 示例 `repo_url=sample` 不可解析
- 现象：`example_params` 对 `repo_url` 生成 `sample`，bare git 目标无法推导 → 提交 400。
- 修复：`template_support.example_params` 对 `repo_url/repository_url/git_url/clone_url` 生成
  `https://git.example.com/org/repo.git`；其余字段仍为中性示例。
- 测试：工作流示例提交 sweep 断言剩余失败集恰为 `{US-412,US-416,US-422,US-426,US-460}`。

### A3｜共享契约缺少 Console 在用端点
- 现象：`api-contract.json` 只覆盖 60 个端点，缺 workflows、approvals、distributions；
  MSW/TS/后端三方无法对这三组做契约断言。
- 修复：新增 8 个端点契约 + 3 个响应 schema；`test_api_contract_alignment.py` 新增
  `test_workflow_catalogue_contract`、`test_approval_gate_contract`、`test_distribution_contract`。
- 结果：契约端点 68/68，字段（含 approval 状态机、distribution receipt）逐项断言。

### A4｜北极星度量缺少“总交付”口径（Q3）
- 现象：`adoption_rate = adopted/(adopted+rejected)`，pending 永不进分母；`value` 把所有 SUCCEEDED
  计为节省人时，被驳回任务也“创造价值”。
- 修复（向后兼容新增字段）：
  - `AdoptionMetrics.delivered`、`delivery_adoption_rate`（adopted∩delivered / delivered）；
  - `ValueMetrics.adopted_task_count`、`adopted_hours_saved`、`candidate_hours_saved`。
  旧字段保留，Console 可渐进接入；新增字段进 `api-contract.json`。
- 测试：`test_adoption_rate_counts_adopted_over_decided`（delivered=4、rate=0.5）、
  `test_value_counts_only_adopted_artifacts_as_realised_hours`、`test_us201_...`（adopted_hours=2.0）。

### A5｜`code_dev` 用户意图在适配层丢失（handler 参数断链）
- 现象：平台 `CodeDevParams.instruction` 被 `_adapt_code_dev` 丢弃，沙箱 `CodeDevParams(extra=forbid)`
  也不接收；US-101/106 的“补测要求”无法进入模型 prompt。
- 修复：runtime `CodeDevParams` 增 `instruction`（≤20k），适配器保留，handler prompt 注入；
  路由键仍由 `ENVELOPE_PARAM_KEYS` 在沙箱入口剥离。
- 测试：`test_code_dev_forwards_instruction_to_the_model`、`test_us101_...`。

### A6｜`classify/extract` 未做 PII 预处理（US-233 隐私验收）
- 现象：`transform=classify/extract` 只做分类/抽取，客户手机号/邮箱进入产物；与 US-233
  “预处理阶段脱敏”冲突。
- 修复：legacy 适配器对 `classify/extract` 自动前置 `pii_mask` 操作
  （`operations=["pii_mask","classify"]`），复用既有 PII 掩码与审计。
- 测试：`test_templates`、`test_workflow_catalog`、`test_us233_ticket_classify_produces_masked_xlsx`
  （断言 `masked_values>=1`、xlsx/classify-report 产出）。

## 4. 剩余缺口（不阻塞本轮）

1. **5 个工作流必须显式分发目标**：US-412/416/422/426（代码仓）与 US-460（webhook）。
   这是租户信息缺失而非 schema 缺陷；错误信息已明确。建议 Console 在选中这些定义时提示填写目标。
2. **US-102 静态检查的 `command` 仍被丢弃**：legacy `code_eval` 适配器只映射 suite/dataset，
   `repo_url/ref/command` 未进入运行时；真实全量编译需要 repo clone + code_run 工作流（P1）。
3. **OpenAPI 未新增路由**：本轮只修 schema/契约文件，`/api/v1/openapi.json` 与 MSW 快照保持一致，
   无漂移。
4. **MCP tools 发现**依赖真实 gateway（`/mcp/my-connectors/{id}/tools` 未纳入静态契约断言），
   由 `test_mcp_*` 与部署联调覆盖。
5. **L4 产品策略**（Q8 初期不跑 agent）仍无提交/调度开关；当前 L4 定义有双人审批门，
   建议下一阶段加 `TIDAL_ALLOW_L4_AGENTS` fail-closed 开关。

## 5. 验证证据

| 验证 | 命令 | 结果 |
|---|---|---|
| 契约对齐（后端） | `pytest tests/unit/apiserver/test_api_contract_alignment.py` | 10 passed |
| 契约对齐（前端 MSW/TS） | `npx vitest run tests/contract/apiContract.test.ts` | 5 passed |
| 全量后端 | `pytest tests -p no:warnings -o addopts="" -q` | **3525 passed, 47 skipped, 0 failed** |
| agent-runtime | `PYTHONPATH=platform:. pytest agent-runtime/tests -q` | **949 passed, 1 skipped, 0 failed** |
| 真实 PG/Redis 集成目录 | `TIDAL_TEST_PG_DSN=...:55432/tidal_iter10_api_story TIDAL_TEST_REDIS_URL=...:56379/1 pytest tests/integration` | **75 passed, 1 skipped, 0 failed** |
| integration 标记 | 同上 `pytest tests -m integration` | **42 passed, 1 skipped, 0 failed** |
| ruff | `ruff check .`（platform + agent-runtime） | All checks passed |
| alembic | `.venv/bin/python -m alembic heads` | 单一 head `0016_task_approvals` |

## 6. 结论

后端 API 在“路径存在性”和“响应契约”两个层面均已对齐 Console：**61/61 路径、68/68 契约端点**。
本轮修复的重点不在补路由，而在**让路由真正可用**：工作流裸分发目标、示例参数、handler 参数保真、
PII 预处理与北极星口径。剩余 5 个工作流需租户侧目标信息、US-102 需真实编译工作流，均已列入 P1/P2。