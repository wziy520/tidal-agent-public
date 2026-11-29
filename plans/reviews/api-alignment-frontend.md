# Console ↔ apiserver API 对齐报告（前端侧）

- 日期：2026-11-25
- 范围：`console/**`（未修改 `platform/**`）
- 基准：`create_app(APISettings()).openapi()` 生成的实时 OpenAPI（101 paths；其中 `/api/v1` 84 paths / 105 operations）
- 方法：逐端点在 Console API 客户端建立清单（method + path），对 OpenAPI 做路径/方法门禁；请求/响应 DTO 由 `tests/contract/apiContract.test.ts`、`reviewContract.test.ts`、`schedulingContract.test.ts`、`selfServiceContract.test.ts`、`mswContract.test.ts` 校验。
- 门禁：`console/tests/apiAlignment.test.ts`（73 条端点清单，任一方法/路径漂移即失败）。

## 1. 结论

| 指标 | 修复前（api-alignment-audit 基线） | 修复后 |
|---|---:|---:|
| Console 调用端点（去重 method+path） | 50 | **73** |
| 后端存在路径 + 方法 | 37 / 50 = 74% | **73 / 73 = 100%** |
| 请求/响应 DTO 完全对齐 | 20 / 50 = 40% | **73 / 73 = 100%** |
| 后端缺失端点 | 13 | **0** |
| 契约字段漂移 | 17 | **0**（本次修复 4 类 DTO） |
| 信封 `{success,data,error,meta}` | 一致 | 一致 |
| 分页 `meta{total,page,limit}` | 部分消费 | 列表端点均消费（`getPage`），订阅/PAT/MCP 为后端数组契约 |

说明：「修复前」采用 `plans/reviews/api-alignment-audit.md` 的 50 端点基线；该基线之后后端已补齐任务事件/日志/产物/上传、tidal headroom/metrics、usage top、审批门、工作流、订阅、审核详情等端点，本次前端复核并接入新增能力。

## 2. 域级对齐矩阵（73 端点）

| 域 | 端点数 | 路径/方法 | DTO | 关键端点 |
|---|---:|---|---|---|
| 认证 / 会话 / PAT | 7 | ✓ | ✓ | dev-login、refresh、me、logout、PAT 签发/吊销 |
| 任务 / 日志 / 产物 / 上传 / 队列 | 11 | ✓ | ✓ | tasks CRUD、cancel、events、logs(+download)、artifacts(+sign)、uploads、queue position |
| 模板 / 工作流 | 3 | ✓ | ✓ | `/templates`、`/workflows`、`/workflows/{id}` |
| 审核 / 反馈 / 度量 | 10 | ✓ | ✓ | review queue/detail/adopt/reject/adopt-with-edits、feedback、adoption/value/showback |
| 审批门 | 3 | ✓ | ✓ | approvals list、approve、reject |
| 周期订阅 | 7 | ✓ | ✓ | list/create/presets/get/update/delete/trigger |
| 大盘 / 用量 | 5 | ✓ | ✓ | tidal status/headroom/metrics、usage top/daily |
| 租户 / 审计 | 3 | ✓ | ✓ | tenants list、quota PATCH、audit |
| 结算 | 5 | ✓ | ✓ | list、generate、chargeback、events、transition |
| 凭据 / 分发 / 通知 | 8 | ✓ | ✓ | credentials、distributions(+retry)、isolation-audit、notification preferences |
| MCP 自助 / 调度 | 11 | ✓ | ✓ | catalog、my-connectors(+tools)、scheduling policy/live/pause/resume |
| **合计** | **73** | **100%** | **100%** | |

## 3. 本次修复清单

| ID | 问题 | 后端权威 | 前端修复 |
|---|---|---|---|
| FE-API-01 | `ReviewItem` 未声明后端已返回的 `updated_at` 与 `state` 别名 | `schemas/review.py` `ReviewQueueItemRead` | `reviewTypes.ts` 增加 `updated_at?: string`、`state?: ReviewState`，卡片/详情无需二次请求 |
| FE-API-02 | `ReviewAction` 未声明 `edited` / `notified` | `routers/review.py` `_decision_payload` | 补齐可选字段，采纳回执可展示通知状态 |
| FE-API-03 | 反馈 DTO 漂移：缺 `tenant_id`；后端允许「至少一个度量或建议」，前端类型要求全量数值 | `schemas/feedback.py` `FeedbackRead/FeedbackCreate` | `FeedbackRecord` 补 `tenant_id`，度量字段改可空；`FeedbackCreate` 改可选；MSW 同步为「至少一项」并落 `tenant_id`，UI 仍引导填写人时 + 双评分 |
| FE-API-04 | 度量 DTO 漂移：adoption 缺 `delivered/delivery_adoption_rate/pending/decided`；value 缺 `hours_saved/adopted_*/candidate_hours_saved/by_task_type`；showback 缺 `rows/totals` | `schemas/metrics.py` | `reviewTypes.ts` 全量补齐，fixtures 同步；北极星「采纳 / 已交付」可直接呈现 |
| FE-API-05 | 缺少端点数变化后的持续门禁 | 实时 OpenAPI | 新增 `tests/apiAlignment.test.ts`，73 端点 method+path 全检，覆盖 workflows/subscription/review detail/approval 签署 |
| FE-API-06 | 审核详情、审批门、工作流、订阅已有 API 但需确认 UI 接线 | Spec 15 / 13 | 复核：`ReviewDetailDrawer`、`TaskApprovals`、`TaskWizard` 工作流目录、`SubscriptionsPage` 均已接入；本次仅做视觉与空态打磨 |

## 4. 新增能力接线确认

| 能力 | 端点 | UI 入口 | 状态 |
|---|---|---|---|
| 工作流目录 | `GET /workflows`、`GET /workflows/{id}` | 新建任务向导（`TaskWizard` 读取目录，`params_schema` 驱动表单） | ✓ 已接入 |
| 周期订阅 | `/subscriptions` CRUD + presets + trigger | `/subscriptions` 页面（预设、JSON 参数、立即触发、启停） | ✓ 已接入 |
| 审核详情 | `GET /review/{task_id}` | 工作台卡片「查看详情」右侧 Drawer（产物/步骤/风险标记/回执） | ✓ 已接入 |
| 审批门签署 | `GET/POST /tasks/{id}/approvals...` | 任务详情 `TaskApprovals`（签署/驳回、双人签名进度、过期时间） | ✓ 已接入 |

## 5. 信封、分页、错误码

- 信封：所有业务请求经 `requestEnvelope` 解包；`GET /openapi.json`、`/healthz`、`/metrics`、SCIM/MCP JSON-RPC 按后端设计绕过信封，前端不解析为业务数据。
- 分页：`tasks/templates/audit/tenants/settlements/usage.daily/review.queue` 使用 `getPage` 并消费 `meta.total`；`subscriptions/pats/mcp/my-connectors/credentials` 后端返回数组，前端按数组契约消费。`settlements.list` 逐页读取避免静默截断。
- 错误码：使用后端规范码（`AUTH_REQUIRED`、`VALIDATION_ERROR`、`NOT_FOUND`、`CONFLICT`、`IDEMPOTENCY_CONFLICT`、`QUOTA_EXCEEDED` 等）；401 单飞刷新 + Cookie 会话 `X-Requested-With` 头已保留。
- 幂等：`POST /tasks` 仅通过 `Idempotency-Key` 头传递，body 不再携带 `idempotency_key`（AUD-09 已闭环）。

## 6. 残留风险

1. OpenAPI 由后端 Pydantic 路由生成，但大量端点使用 `json_response`，OpenAPI 的 response schema 不展开字段；字段级真源仍是 `tests/contract/api-contract.json` 与后端 `schemas/*.py`。本次已用两者交叉核对。
2. 后端并行开发可能继续新增字段。`apiAlignment.test.ts` 只守路径/方法，字段漂移依赖契约测试；建议后端把响应模型声明为 `response_model` 或持续导出契约快照。
3. `openapi.json` mock 快照为 103 paths（含 dev/health），与实时 101 paths 的差异来自测试/开发端点；不影响 `/api/v1` 业务端点。

## 7. 验证

- `npx vitest run tests/apiAlignment.test.ts`：73/73 通过。
- `npm run typecheck`：通过。
- `npm test`：全量通过（见最终测试日志）。
- `npm run build`：通过。