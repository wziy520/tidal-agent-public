# TidalAgent API 契约对齐审计

> 审计对象：前端 Console ↔ 后端 apiserver / 网关 ↔ 平台 MCP Server ↔ 域契约（01a）↔ OpenAPI / MSW Mock。
> 审计方式：逐文件静态比对（未启动服务、未改代码）。契约基准为 `plans/specs/01a-domain-contract.md` §9 / §13，其次为各路由实际 Pydantic schema。
> 结论：**路径/方法层面基本覆盖，但请求/响应 schema 存在系统性漂移；Console 在真实后端下有多条核心链路会直接失败（Mock 掩盖了这些缺口）。**

---

## 1. 总览

| 指标 | 数值 |
|---|---|
| 后端 HTTP 端点总数（apiserver + 网关/工作器） | **144**（apiserver 99；modelgateway 5、mcpgateway 5、distributor 14、notifier 6、scheduler 3、runner 9、watchdog 3） |
| 前端实际调用的端点（去重 path+method） | **50** |
| 后端存在（path+method） | **37 / 50 = 74%** |
| 完全对齐（路径+方法+请求体+响应体） | **20 / 50 = 40%** |
| 前端调用但后端缺失 | **13** |
| 后端存在但契约不一致 | **17** |
| 不一致清单条目（含 Mock/OpenAPI/MCP 层） | **50** |
| 其中阻断性（P0） | **14** |
| 功能性（P1） | **24** |
| Cosmetic / Mock 偏差（P2） | **12** |

> 说明：`/api/v1/openapi.json`、`/healthz`、`/metrics`、SCIM、`/mcp/tidal` 的 JSON-RPC 在中间件层按设计绕过业务信封（`middleware.py:19-33`），不计为响应体偏差。

---

## 2. 端点对齐矩阵

图例：✓ 一致；△ 存在但契约不一致；✗ 后端缺失；`—` 前端未调用。

### 2.1 认证 / 会话 / PAT

| 前端调用（file:line） | 方法 + 路径 | 后端 | Mock | Schema | 结论 |
|---|---|---|---|---|---|
| `api/auth.ts:6` | POST `/auth/dev-login` | ✓ `auth.py:59` | ✓ `handlers.ts:139` | △ 请求字段 `username` vs `uid`；响应 `LoginResponse` vs `{token,token_type,expires_in}` | **△ 阻断** |
| `api/client.ts:69` | POST `/auth/refresh` | ✗ | ✓ `handlers.ts:149` | — | **✗** |
| `api/auth.ts:16` | GET `/me` | ✗（真实为 `/auth/me`） | ✓ `handlers.ts:160` | △ `SessionUser`（camelCase）vs `MeResponse`（snake_case） | **✗+△** |
| `api/pats.ts:14` | GET `/auth/pats` | ✓ `pats.py:118` | ✓ `patHandlers.ts:86` | △ 响应缺 `owner_uid` | **△** |
| `api/pats.ts:18` | POST `/auth/pats` | ✓ `pats.py:99` | ✓ `patHandlers.ts:97` | △ 返回扁平元数据+token vs `{token,pat}` | **△ 阻断** |
| `api/pats.ts:27` | DELETE `/auth/pats/{id}` | ✓ `pats.py:135` | ✓（另 mock 多出 POST `/revoke`） | △ 响应缺 `owner_uid` | **△** |
| — | GET `/auth/oauth2/login` | ✓ `oauth2_auth.py:72` | — | △ 查询参数 `redirect_to` vs 前端 `returnTo` | **△** |
| — | GET `/auth/callback`、GET `/auth/oauth2/callback`、POST `/auth/oauth2/service-token`、POST `/auth/dev-token` | ✓ | — | — | 后端内部/浏览器流 |

### 2.2 任务 / 日志 / 产物 / 上传 / 队列

| 前端调用（file:line） | 方法 + 路径 | 后端 | Mock | Schema | 结论 |
|---|---|---|---|---|---|
| `api/tasks.ts:21` | GET `/tasks` | ✓ `tasks.py:147` | ✓ `handlers.ts:167` | △ 后端忽略 `q`；`Task` 缺 `idempotency_key` | **△** |
| `api/tasks.ts:31` | GET `/tasks/{id}` | ✓ `tasks.py:175` | ✓ `handlers.ts:366` | △ `TaskRead` 无 `idempotency_key` | **△** |
| `api/tasks.ts:35` | POST `/tasks` | ✓ `tasks.py:92` | ✓ `handlers.ts:186` | △ 请求体多 `idempotency_key`，后端 `extra="forbid"` | **△ 阻断** |
| `api/tasks.ts:47` | POST `/tasks/{id}/cancel` | ✓ `tasks.py:192` | ✓ `handlers.ts:337` | △ 后端返回最小对象，前端按 `Task` 解构 | **△** |
| `api/tasks.ts:57` | GET `/tasks/{id}/events` | ✗ | ✓ `handlers.ts:268` | — | **✗** |
| `api/tasks.ts:66` | GET `/tasks/{id}/logs` | ✗ | ✓ `handlers.ts:289` | — | **✗** |
| `api/tasks.ts:104` | GET `/tasks/{id}/logs/download` | ✗ | ✓ `handlers.ts:279` | — | **✗** |
| `api/tasks.ts:77` | GET `/tasks/{id}/artifacts` | ✗ | ✓ `handlers.ts:309` | — | **✗** |
| `api/tasks.ts:85` | GET `/tasks/{id}/artifacts/sign` | ✗ | ✓ `handlers.ts:302` | — | **✗** |
| `api/tasks.ts:93` | POST `/uploads` | ✗ | ✓ `handlers.ts:471` | — | **✗** |
| `api/tasks.ts:81` | GET `/queue/position/{id}` | ✓ `tidal_status.py:37` | ✓ `handlers.ts:374` | △ 缺 `global_position`、`estimated_window_start`；多 `state` | **△** |
| `api/templates.ts:4` | GET `/templates` | ✓ `templates.py:24` | ✓ `handlers.ts:389` | △ `TemplateRecord` vs Console `Template` 字段体系不同 | **△ 阻断** |

### 2.3 仪表盘 / 用量

| 前端调用（file:line） | 方法 + 路径 | 后端 | Mock | Schema | 结论 |
|---|---|---|---|---|---|
| `api/tidal.ts:5` | GET `/tidal/status` | ✓ `tidal_status.py:23` | ✓ `handlers.ts:398` | △ 扁平快照 vs `{window,headroom,summary,quota}`；警告时 `data=null` | **△ 阻断** |
| `api/tidal.ts:9` | GET `/tidal/headroom` | ✗ | ✓ `handlers.ts:432` | — | **✗** |
| `api/tidal.ts:13` | GET `/tidal/metrics` | ✗ | ✓ `handlers.ts:437` | — | **✗** |
| `api/tidal.ts:17` | GET `/usage/top` | ✗ | ✓ `handlers.ts:464` | — | **✗** |
| `api/usage.ts:11` | GET `/usage/daily` | ✓ `usage.py:82` | ✓ `handlers.ts:445` | ✓ `UsageDailyRow` 逐字段一致 | **✓** |

### 2.4 租户 / 审计

| 前端调用（file:line） | 方法 + 路径 | 后端 | Mock | Schema | 结论 |
|---|---|---|---|---|---|
| `api/admin.ts:4` | GET `/tenants` | ✓ `tenants.py:35` | ✓ `handlers.ts:479` | △ `Tenant` 类型缺 `status`/org 字段，`kind` 缺 `org_unit` | **△** |
| `api/admin.ts:8` | PATCH `/tenants/{id}/quota` | ✗（仅 PUT `/tenants/{id}` `tenants.py:71`） | ✓ `handlers.ts:495` | — | **✗** |
| `api/admin.ts:17` | GET `/audit` | ✓ `audit.py:38` | ✓ `handlers.ts:535` | △ `AuditEntryRead{seq,actor,resource_id,...}` vs `AuditEntry{id,actor_uid,target,...}` | **△** |

### 2.5 结算

| 前端调用（file:line） | 方法 + 路径 | 后端 | Mock | Schema | 结论 |
|---|---|---|---|---|---|
| `api/settlements.ts:12` | GET `/settlements` | ✓ `settlements.py:45` | ✓ `workflowHandlers.ts:285` | ✓ 记录字段一致（分页 meta 被前端忽略） | **✓** |
| `api/settlements.ts:17` | POST `/settlements/generate` | ✓ `settlements.py:65` | ✓ `workflowHandlers.ts:305` | △ 后端 `tenant_id` 必填，前端可选且 UI 不传 | **△** |
| `api/settlements.ts:26` | POST `/settlements/{id}/{action}` | ✓ `settlements.py:118` | ✓ `workflowHandlers.ts:369` | ✓ | **✓** |
| `api/settlements.ts:41` | GET `/settlements/{id}/events` | ✗ | ✓ `workflowHandlers.ts:350` | — | **✗** |

### 2.6 凭据 / 分发 / 通知

| 前端调用（file:line） | 方法 + 路径 | 后端 | Mock | Schema | 结论 |
|---|---|---|---|---|---|
| `api/credentials.ts:5` | GET `/credentials` | ✓ `credentials.py:49` | ✓ `workflowHandlers.ts:135` | ✓ | **✓** |
| `api/credentials.ts:9` | POST `/credentials` | ✓ `credentials.py:30` | ✓ `workflowHandlers.ts:142` | ✓ | **✓** |
| `api/credentials.ts:18` | DELETE `/credentials/{id}` | ✓ `credentials.py:63` | ✓ `workflowHandlers.ts:183` | △ 后端返回 `{id,status}`，前端按 `Credential`（值未使用） | **△ cosmetic** |
| `api/distributions.ts:10` | GET `/tasks/{id}/distributions` | ✓ `distributions.py:142` | ✓ `workflowHandlers.ts:197` | ✓ | **✓** |
| `api/distributions.ts:14` | POST `/distributions/{id}/retry` | ✓ `distributions.py:160` | ✓ `workflowHandlers.ts:204` | ✓ | **✓** |
| `api/distributions.ts:36` | GET `/distributions/isolation-audit` | ✓ `distributions.py:78` | ✓ `schedulingHandlers.ts:190` | ✓（`meta.alerts` 为额外字段） | **✓** |
| `api/notifications.ts:5` | GET `/notifications/preferences` | ✓ `notifications.py:29` | ✓ `workflowHandlers.ts:232` | ✓ | **✓** |
| `api/notifications.ts:9` | PUT `/notifications/preferences` | ✓ `notifications.py:39` | ✓ `workflowHandlers.ts:246` | ✓ | **✓** |

### 2.7 MCP 自助 / 调度

| 前端调用（file:line） | 方法 + 路径 | 后端 | Mock | Schema | 结论 |
|---|---|---|---|---|---|
| `api/mcp.ts:15` | GET `/mcp/catalog` | ✓ `mcp_config.py:85` | ✓ `mcpHandlers.ts:122` | △ 后端返回对象 `{connectors,total,registered_servers}`；行字段与 `CatalogConnector` 不同 | **△ 阻断** |
| `api/mcp.ts:19` | GET `/mcp/my-connectors` | ✓ `mcp_config.py:104` | ✓ `mcpHandlers.ts:128` | ✓（后端多 `updated_at`） | **✓** |
| `api/mcp.ts:23` | POST `/mcp/my-connectors` | ✓ `mcp_config.py:117` | ✓ `mcpHandlers.ts:135` | ✓（后端 `credential_id` 可空，兼容） | **✓** |
| `api/mcp.ts:34` | PUT `/mcp/my-connectors/{id}` | ✓ `mcp_config.py:156` | ✓ `mcpHandlers.ts:197` | ✓ | **✓** |
| `api/mcp.ts:49` | DELETE `/mcp/my-connectors/{id}` | ✓ `mcp_config.py:178` | ✓ `mcpHandlers.ts:224` | ✓（响应值未使用） | **✓** |
| `api/mcp.ts:61` | GET `/mcp/my-connectors/{id}/tools` | ✓ `mcp_config.py:196` | ✓ `mcpHandlers.ts:166` | △ 后端缺 `discovered_at`/`level`/`pinned_status`；多 `server_name`/`tool_count` | **△** |
| `api/scheduling.ts:10` | GET `/admin/scheduling-policy` | ✓ `scheduling_admin.py:164` | ✓ `schedulingHandlers.ts:103` | ✓（后端多 `mode`） | **✓** |
| `api/scheduling.ts:14` | PUT `/admin/scheduling-policy` | ✓ `scheduling_admin.py:173` | ✓ `schedulingHandlers.ts:110` | ✓ | **✓** |
| `api/scheduling.ts:24` | GET `/scheduling/live` | ✓ `scheduling_live.py:105` | ✓ `schedulingHandlers.ts:139` | ✓（后端为超集） | **✓** |
| `api/scheduling.ts:40/44` | POST `/admin/scheduling/{pause,resume}` | ✓ `scheduling_admin.py:256/268` | ✓ `schedulingHandlers.ts:152` | ✓ | **✓** |

### 2.8 OpenAPI

| 前端调用 | 方法 + 路径 | 后端 | Mock | 结论 |
|---|---|---|---|---|
| `api/openapi.ts:27` | GET `/openapi.json`（解析为 `/api/v1/openapi.json`） | ✓ `app.py:543` | ✓ `openapiHandlers.ts:6` | 路径 ✓；Mock 文档内容与真实规范不一致（见 AUD-47） |

---

## 3. 不一致清单

> 严重级：**P0 阻断**（核心链路不可用/崩溃）、**P1 功能**（功能异常或降级）、**P2 cosmetic / Mock 偏差**。

### 3.1 认证与会话

**AUD-01｜P0｜POST /auth/dev-login 请求体字段不一致**
- 位置：`console/src/api/auth.ts:6-13`、`console/src/auth/AuthContext.tsx:65-69` ↔ `platform/services/apiserver/routers/auth.py:59-61`、`platform/services/apiserver/schemas/auth.py:12-17`
- 差异：前端发送 `{username}`；后端 `DevTokenRequest` 要求 `uid` 且 `extra="forbid"`，同时 `tenant_id/role` 可选。真实后端会返回 400 `VALIDATION_ERROR`。
- 修复：前端改发 `{uid: username}`（或后端增加 `username` 别名 `AliasChoices`），并在 mock 同步。

**AUD-02｜P0｜POST /auth/dev-login 响应体不一致**
- 位置：`console/src/api/types.ts:396-401`、`console/src/auth/tokenStore.ts:46-51` ↔ `platform/services/apiserver/routers/auth.py:36-51`
- 差异：前端期望 `{access_token, refresh_token, expires_in, user{uid,tenantId,role,displayName}}`；后端只返回 `{token, token_type, expires_in}`。`tokenStore.setSession` 读到 `access_token=undefined`，后续请求无 Bearer。
- 修复：统一登录响应契约（建议后端返回 Console 形状，或前端适配 `token` 并增加 `/auth/me` 拉取用户）。

**AUD-03｜P0｜POST /auth/refresh 后端缺失**
- 位置：`console/src/api/client.ts:69-87`、`console/src/auth/AuthContext.tsx:39-48` ↔ 后端无此路由（`grep refresh` 无结果）
- 差异：单飞刷新、启动会话恢复全部 404；Token 过期即强制登出。
- 修复：apiserver 增加 `POST /api/v1/auth/refresh`（校验 refresh token/会话，签发新 JWT），并让 dev-login 返回 refresh_token；或前端改为 HttpOnly Cookie 会话模式。

**AUD-04｜P0｜GET /me 路径错误**
- 位置：`console/src/api/auth.ts:16-20` ↔ `platform/services/apiserver/routers/auth.py:158-168`
- 差异：前端调用 `/api/v1/me`；后端注册为 `/api/v1/auth/me`。
- 修复：前端改为 `/auth/me`（或后端增补 `/me` 别名）。

**AUD-05｜P1｜GET /auth/me 响应字段不一致**
- 位置：`console/src/api/types.ts:389-394` ↔ `platform/services/apiserver/schemas/auth.py:28-33`
- 差异：前端 `SessionUser{uid,tenantId,displayName}`；后端 `{uid,tenant_id,role,scopes}`，无 `displayName`、使用 snake_case。
- 修复：统一 `SessionUser` 契约（建议后端补 `displayName` 并前端改 `tenant_id`，或在 client 层做映射）。

**AUD-06｜P0｜OAuth2 Cookie 会话无法执行写操作（CSRF 头缺失）**
- 位置：`console/src/api/client.ts:119-127`（不发送 `X-Requested-With`）↔ `platform/services/apiserver/auth/deps.py:103-109`
- 差异：后端对 Cookie 来源的 POST/PUT/PATCH/DELETE 要求 `X-Requested-With`，Console 仅发送 `Authorization`（OAuth2 回跳后没有内存 access token），所有写请求 401。
- 修复：OAuth2 回跳后通过 `/auth/me` 建会话并写入 access token，或前端统一附带 `X-Requested-With: XMLHttpRequest`。

**AUD-07｜P1｜OAuth2 登录查询参数名不一致**
- 位置：`console/src/pages/LoginPage.tsx:55`（`?returnTo=`）↔ `platform/services/apiserver/routers/oauth2_auth.py:72-92`（`redirect_to`）
- 差异：`returnTo` 被忽略，回跳固定到默认地址。
- 修复：前端改用 `redirect_to`，或后端声明 `Query(alias="returnTo")`。

**AUD-08｜P2｜缺少登出端点**
- 位置：`console/src/auth/AuthContext.tsx:71-74`（仅清内存/存储）↔ 后端无 `/auth/logout`
- 差异：HttpOnly Cookie 会话无法被清除。
- 修复：新增 `POST /api/v1/auth/logout` 清 Cookie。

### 3.2 任务 / 产物 / 上传

**AUD-09｜P0｜POST /tasks 请求体多出 `idempotency_key` 被拒**
- 位置：`console/src/components/form/TaskWizard.tsx:161-169`、`console/src/api/tasks.ts:35-40`、`console/src/api/types.ts:88-97` ↔ `platform/services/apiserver/schemas/tasks.py:117-144`（`extra="forbid"`）
- 差异：Wizard 每次提交都把 `idempotency_key` 放进 body，同时放 `Idempotency-Key` 头；后端顶层 schema 拒绝未知字段 → **所有提交 400**。
- 修复：Console 从 body 移除 `idempotency_key`，仅用 header（契约 §9 即如此）；或后端对该字段设 `exclude=True`/允许。

**AUD-10｜P1｜GET /tasks 的 `q` 关键字过滤未实现**
- 位置：`console/src/api/tasks.ts:21-29`、`console/src/hooks/useTasks.ts:16-23` ↔ `platform/services/apiserver/routers/tasks.py:152-160`
- 差异：前端传 `q`，后端签名无该参数，FastAPI 忽略 → 搜索不生效；Mock 实现了过滤。
- 修复：后端增加 `q` 参数并在 `TaskService.list_tasks` 过滤 title/params；或前端移除搜索。

**AUD-11｜P1｜GET /tasks、GET /tasks/{id} 响应缺 `idempotency_key`**
- 位置：`console/src/api/types.ts:50-77`（`Task` 含 `idempotency_key`）↔ `platform/services/apiserver/schemas/tasks.py:154-215`（`TaskRead` 无该字段）
- 差异：TS 类型声明了永不返回的字段。
- 修复：后端 `TaskRead` 增加 `idempotency_key`，或前端移除以匹配响应。

**AUD-12｜P1｜POST /tasks/{id}/cancel 响应形状不一致**
- 位置：`console/src/api/tasks.ts:47-54`（`apiPost<Task>`）、`console/src/hooks/useTasks.ts:32-41` ↔ `platform/services/apiserver/routers/tasks.py:218-223`
- 差异：后端返回 `{task_id,state,already_cancelled,cancelled_at}`，前端按完整 `Task` 类型接收（当前仅触发缓存失效所以未崩溃，但类型契约错误，且 UI 无法读取 `already_cancelled`/`cancelled_at`）。
- 修复：定义 `TaskCancelResult` 类型并对齐；或后端返回 `TaskRead`。

**AUD-13｜P0｜GET /tasks/{id}/events 后端缺失**
- 位置：`console/src/api/tasks.ts:57-64`、`console/src/hooks/useTask.ts:22-32`、`TaskDetailPage.tsx:26/103` ↔ 后端无路由
- 差异：任务详情时间线在生产 404（前端把 404 降级为空事件，功能缺失）。
- 修复：后端基于 `TaskEvent`/审计或事件流新增只读端点（契约 §9 未列，但 Console 依赖）。

**AUD-14｜P0｜GET /tasks/{id}/logs 与 `/logs/download` 后端缺失**
- 位置：`console/src/api/tasks.ts:66-75,104-106`、`TaskLogViewer.tsx:18` ↔ 后端无路由
- 差异：日志查看与下载不可用（404 时前端降级空日志）。
- 修复：apiserver 代理对象存储/runner 日志，或新增日志查询端点。

**AUD-15｜P0｜GET /tasks/{id}/artifacts 与 `/artifacts/sign` 后端缺失**
- 位置：`console/src/api/tasks.ts:77-91`、`TaskDetailPage.tsx:28/73/124` ↔ 后端无路由（runner 有内部 `/internal/v1/artifacts/presign`，未暴露）
- 差异：产物列表与签名下载不可用。
- 修复：apiserver 暴露产物清单与预签名端点，内部调用 runner。

**AUD-16｜P0｜POST /uploads 后端缺失**
- 位置：`console/src/api/tasks.ts:93-102`、`components/form/fields/FileField.tsx:46` ↔ 后端无路由
- 差异：表单文件上传失败（前端有降级为伪 URI 的逻辑，但真实上传不可用）。
- 修复：新增 uploads（预签名/直传）端点，或明确前端走对象存储直传。

**AUD-17｜P1｜GET /queue/position/{id} 响应字段不一致**
- 位置：`console/src/api/types.ts:543-548`、`components/tasks/TaskQueuePosition.tsx:22-31` ↔ `platform/services/apiserver/services/task_service.py:118-131`
- 差异：后端仅 `{task_id,state,position}`；前端渲染 `global_position`、`estimated_window_start`（undefined / Invalid Date）。
- 修复：后端补齐全局位置与预计窗口开始时间，或前端按现有字段渲染。

### 3.3 模板

**AUD-18｜P0｜GET /templates 响应模型与 Console 模板模型完全不同**
- 位置：`console/src/api/types.ts:438-453`、`components/form/StepTemplate.tsx:36-91`、`components/form/StepParams.tsx:16-27` ↔ `platform/services/apiserver/schemas/templates.py:34-57`、`platform/services/apiserver/seed_templates.py:74+`
- 差异：后端 `TemplateRecord{scope,display_name,version:int,defaults,artifact_schema,checkpoint_unit,trust_level,...}`；前端 `Template{group,version:string,description,roles,zero_code,params_schema(富 schema),default_params,example_params,artifacts,sensitivity}`。前端 `template.roles.join(...)`（`StepTemplate.tsx:84`）在 `roles=undefined` 时 **抛 TypeError**，任务向导崩溃。
- 修复：以后端为准定义 DTO 并在前端映射（group←scope、default_params←defaults、version→string、补 roles/example_params/artifacts），或后端响应增加 Console 需要的展示字段。

### 3.4 仪表盘 / 用量

**AUD-19｜P0｜GET /tidal/status 响应结构完全不匹配**
- 位置：`console/src/api/types.ts:536-541`、`pages/DashboardPage.tsx:79-100`、`hooks/useTidalStatus.ts:44-52`、`pages/UsagePage.tsx:29` ↔ `platform/services/apiserver/services/status_service.py:44-60`、`routers/tidal_status.py:23-34`
- 差异：后端扁平 `{ts,window_open,override,next_transition,headroom:number,margins,admittable,pool_thresholds,queue_depth:{global,tenant},running_tasks:{...},quota,warning}`；前端期望 `{window:{state,...},headroom:{...},summary:{queued,running,...},quota}`。`status.window.state` 在真实后端下抛错，Dashboard 崩溃。
- 修复：后端聚合为契约形状（window/headroom/summary/quota），或前端适配扁平结构；Mock 必须同步。

**AUD-20｜P1｜GET /tidal/status 警告时 data=null 触发前端 EmptyData**
- 位置：`platform/services/apiserver/routers/tidal_status.py:29-34` ↔ `console/src/api/client.ts:169-173`
- 差异：快照缺失时后端返回 `success:true,data:null,meta.warning`；`apiGet` 将 `data===null` 当作错误抛出。Dashboard 进入错误/降级态且拿不到 warning。
- 修复：后端返回结构化 partial 数据并保留 `meta.warning`（`paginated` 已有 warning 机制），前端消费 warning。

**AUD-21｜P1｜GET /tidal/headroom 后端缺失**
- 位置：`console/src/api/tidal.ts:9-11` ↔ 后端无路由
- 修复：新增端点或前端从 `/tidal/status` 派生。

**AUD-22｜P1｜GET /tidal/metrics 后端缺失**
- 位置：`console/src/api/tidal.ts:13-15`、`hooks/useTidalStatus.ts:19-28` ↔ 后端无路由（前端有 fallback 累积视图）
- 修复：新增历史吞吐端点，或正式移除并只保留 fallback。

**AUD-23｜P1｜GET /usage/top 后端缺失**
- 位置：`console/src/api/tidal.ts:17-19`、`hooks/useTidalStatus.ts:30-37` ↔ 后端无路由
- 修复：新增租户 Top N 用量端点（`usage_service` 可复用），或前端下线该组件。

**AUD-24｜P2｜GET /usage/daily 分页 meta 被前端忽略**
- 位置：`console/src/api/usage.ts:11-19`（`apiGet<UsageDailyRow[]>`，请求 limit=1000）↔ `platform/services/apiserver/routers/usage.py:82-118`
- 差异：后端分页（default 200、max 1000），前端不消费 meta，超过 1000 行会静默截断。
- 修复：前端用 `getPage` 并展示 total/分页，或后端提供导出全量。

### 3.5 租户 / 审计

**AUD-25｜P1｜PATCH /tenants/{id}/quota 后端缺失**
- 位置：`console/src/api/admin.ts:8-15`、`hooks/useAdmin.ts:25-34`、`pages/TenantAdminPage.tsx:20-29` ↔ `platform/services/apiserver/routers/tenants.py:71-85`（仅 PUT `/tenants/{id}`）
- 差异：配额编辑生产环境 404/405；Mock 实现了 PATCH。
- 修复：后端新增 `PATCH /tenants/{id}/quota`（复用 `TenantUpdate.quota`），或前端改调 PUT。

**AUD-26｜P1｜GET /audit 响应字段与前端 `AuditEntry` 不匹配**
- 位置：`console/src/api/types.ts:550-559`、`components/admin/AuditTable.tsx:24-26` ↔ `platform/services/apiserver/schemas/audit.py:11-25`
- 差异：后端 `{seq,ts,tenant_id,actor,action,resource_type,resource_id,payload,request_id,ip,prev_hash,hash}`；前端 `{id,tenant_id,actor_uid,action,target,ts,hash,prev_hash}`。审计表格的 “操作者/目标” 两列为空。
- 修复：统一 DTO（后端补 `id`/`actor_uid`/`target` 别名，或前端映射 `seq/actor/resource_id`）。

**AUD-27｜P2｜Tenant 类型缺 `status` / org 绑定字段且 `kind` 缺 `org_unit`**
- 位置：`console/src/api/types.ts:106-114`、`components/admin/TenantTable.tsx:46-52` ↔ `platform/services/apiserver/schemas/tenants.py:53-67`
- 差异：后端返回 `status`、`org_unit_id/bu/data_domain/sovereignty_profile`、`kind` 可为 `org_unit`；前端未声明。
- 修复：前端补齐类型；`kind` 渲染增加 `org_unit` 分支。

### 3.6 结算

**AUD-28｜P1｜POST /settlements/generate 请求字段必填性不一致**
- 位置：`console/src/api/settlements.ts:7-10`、`pages/SettlementsPage.tsx:40` ↔ `platform/services/apiserver/schemas/settlements.py:21-23`
- 差异：后端 `tenant_id` 必填（`min_length=1`），前端类型可选且页面只传 `{period}` → 400。
- 修复：后端改为按 period 批量生成（tenant_id 可选），或前端在 UI 选择租户后必传。

**AUD-29｜P1｜GET /settlements/{id}/events 后端缺失**
- 位置：`console/src/api/settlements.ts:41-43`、`hooks/useSettlements.ts:16-24`、`SettlementDetailPanel` ↔ 后端无路由
- 差异：结算详情时间线不可用。
- 修复：后端基于审计/结算历史提供事件端点。

**AUD-30｜P2｜POST /settlements/chargeback 后端有、前端未接**
- 位置：`platform/services/apiserver/routers/settlements.py:83-115`
- 差异：BU 分摊视图缺 Console 入口（如属计划内可忽略）。
- 修复：补 Console 页面或从 OpenAPI 标记为管理面。

### 3.7 MCP 自助 / 平台 MCP

**AUD-31｜P0｜GET /mcp/catalog 响应形状与前端不匹配**
- 位置：`console/src/api/mcp.ts:15-17`、`pages/McpPage.tsx:60-77`、`components/mcp/CatalogTable.tsx:14` ↔ `platform/services/apiserver/services/mcp_config_service.py:101-119`
- 差异：后端 `data` 是对象 `{connectors:[...],total,registered_servers}`；前端把 `data` 当数组 `.filter` → **TypeError**。Mock 返回数组，掩盖问题。
- 修复：后端返回数组（把统计放到 `meta`），或前端读取 `data.connectors`。

**AUD-32｜P1｜Catalog 行字段与 `CatalogConnector` 不一致**
- 位置：`console/src/api/types.ts:592-604`、`components/mcp/CatalogTable.tsx:27/123/153`、`ConnectorConfigModal.tsx:63/175` ↔ `platform/services/apiserver/mcp_catalog.py:28-41`
- 差异：前端需要 `category`(枚举 code/…)、`mapped_roles`、`sensitivity`、`description`、`tools: McpToolInfo[]`、`auth_model` U1-U4；后端返回 `category` 中文串、`roles`、`data_level`(L1-L4)、`tools: string[]`、`identity_mode`、`server_name`，无 `mapped_roles/sensitivity/description`。
- 修复：定义统一 Catalog DTO 并在服务端映射（category 枚举→中文标签由前端做，tools 生成含 tool_uid/level/pinned_status 的对象）。

**AUD-33｜P1｜GET /mcp/my-connectors/{id}/tools 响应缺字段**
- 位置：`console/src/api/types.ts:583-590,637-642`、`components/mcp/MyConnectorList.tsx:39-74,111-117` ↔ `platform/services/apiserver/services/mcp_config_service.py:256-291`
- 差异：后端返回 `{config_id,connector_id,server_name,tools,tool_count}`，tool 项为 `{name,description,input_schema,schema_hash,tool_uid,state,allowed}`；前端需要 `discovered_at`、tool.`level`、tool.`pinned_status`。UI `formatDateTime(undefined)` 与 `ToolPinnedBadge(undefined)` 异常。
- 修复：后端补 `discovered_at`，并把 `state` 映射为 `pinned_status`、补充 `level`；或前端适配。

**AUD-34｜P2｜平台 MCP 工具无 `outputSchema`**
- 位置：`platform/services/apiserver/mcp_tools.py:273-349`（仅 `inputSchema`）
- 差异：契约要求工具 inputSchema/outputSchema 与服务层对齐；11 个工具均未声明 outputSchema（`structuredContent` 有返回但无 schema）。
- 修复：为每个工具补 `outputSchema`，尤其是 submit/list/get/cancel/queue。

**AUD-35｜P2｜平台 MCP 工具与 REST 服务层响应形状不完全一致**
- 位置：`platform/services/apiserver/mcp_tools.py:603-720`
- 差异：
  - `tidal_list_pats` 返回 `{tokens:[...]}`，REST `GET /auth/pats` 返回数组；
  - `tidal_manage_credential` 返回的凭据视图缺 `last_used_at`（REST `CredentialRead` 有）；
  - `tidal_submit_task` 强制 `idempotency_key`、`tidal_cancel_task` 强制 `reason`（REST 均可选）；
  - `tidal_get_task` 输出为投影，缺 `tenant_id/owner_uid/params/est_*`（有意的裁剪，需在 schema 中明确）。
- 修复：对齐字段命名与集合形状；在 outputSchema 中固化裁剪后的字段。

**AUD-36｜P2｜平台 MCP Server 挂载路径 `/mcp/tidal`**
- 位置：`platform/services/apiserver/app.py:96,236`
- 差异：§12 只说“apiserver 内提供工具”，未规定路径；网关代理路径为 `/mcp/{server_name}`（`mcpgateway/routes.py:21-22`）。需确认注册表名 `tidal` 与 apiserver 路由一致，避免代理 404。
- 修复：在部署/注册表明确 `server_name=tidal → /mcp/tidal`，或统一命名。

### 3.8 PAT scope 对齐

**AUD-37｜P1｜Console 可授予的 PAT scope 少于后端合法集合**
- 位置：`console/src/api/types.ts:687-708` ↔ `platform/tidal/selfservice.py:22-41`、`platform/services/apiserver/auth/pat.py:50-100`
- 差异：前端缺 `credentials:read`、`pats:manage`；后端 `GET /credentials` 需要 `credentials:read`，PAT 管理（`/auth/pats`）与 MCP `tidal_create_pat`/`tidal_list_pats` 需要 `pats:manage`。Console 无法签发具备这些能力的 PAT。
- 修复：前端补齐两个 scope 及元数据文案（`PAT_SCOPE_META`），保持与后端 `PAT_SCOPES` 单一事实源。

### 3.9 MSW Mock 与真实契约偏差（Mock 掩盖后端缺口）

**AUD-38｜P1（Mock）｜Mock 实现了后端不存在的 13 个端点**
- 位置：`console/src/mocks/handlers.ts:149,160,268,279,289,302,309,432,437,464,471,495`、`workflowHandlers.ts:350`
- 影响：Vitest / dev mock 下全部通过，但真实后端缺失（AUD-13～16、21～23、25、29）。
- 修复：后端补齐后再保留 Mock；或在 Mock 中标注 `TODO backend`。

**AUD-39｜P1（Mock）｜dev-login / me 的 Mock 契约与真实后端不同**
- 位置：`console/src/mocks/handlers.ts:139-165`
- 差异：Mock 发 `username`、返回 `LoginResponse`、`/api/v1/me`；真实后端为 `uid`、`{token,...}`、`/auth/me`。
- 修复：Mock 严格镜像真实契约（字段名、路径、错误码）。

**AUD-40｜P1（Mock）｜任务 cancel / queue position / tidal status Mock 形状**
- 位置：`handlers.ts:337-386,398-430`
- 差异：Mock cancel 返回完整 `Task`（后端最小对象）；queue position 返回 `global_position/estimated_window_start`（后端无）；tidal status 返回嵌套结构（后端扁平）。
- 修复：Mock 以真实 schema 为准，或把前端改为可兼容。

**AUD-41｜P1（Mock）｜MCP catalog / tools Mock 形状**
- 位置：`mcpHandlers.ts:122-183`
- 差异：catalog 返回富数组（含 `tools` 对象、`sensitivity`、`mapped_roles`）；真实后端返回对象 + 字符串工具名。tools 返回 `discovered_at/tools(McpToolInfo)`；真实后端缺这些字段。
- 修复：以统一 DTO 重写 Mock 与真实响应。

**AUD-42｜P1（Mock）｜PAT Mock 创建/吊销形状**
- 位置：`patHandlers.ts:97-169`
- 差异：创建返回 `{token,pat}`（真实后端扁平）；另注册了后端不存在的 `POST /auth/pats/{id}/revoke`；列表含 `owner_uid`。
- 修复：对齐真实扁平响应并删除多余端点。

**AUD-43｜P1（Mock）｜结算 Mock 允许省略 tenant_id / 提供 events**
- 位置：`workflowHandlers.ts:305-367`
- 差异：Mock 的 generate 允许无 `tenant_id` 并自动挑选租户（后端必填）；`/{id}/events` 后端不存在。
- 修复：对齐必填约束与端点存在性。

**AUD-44｜P2（Mock）｜Mock 错误码使用异常类名而非后端规范码**
- 位置：`console/src/mocks/httpUtils.ts`（`fail`）、各处 `fail('AuthError'|'NotFound'|'QuotaExceeded'|'InvalidTransition'|'Conflict'...)` ↔ `platform/services/apiserver/error_mapping.py:31-93`
- 差异：后端规范化大写码（`AUTH_REQUIRED`/`NOT_FOUND`/`QUOTA_EXCEEDED`/`INVALID_TRANSITION`/`CONFLICT`/`IDEMPOTENCY_CONFLICT`）。
- 修复：Mock 直接使用后端规范错误码。

**AUD-45｜P1｜前端依赖错误码 `Conflict` 判断幂等冲突，真实后端不返回该码**
- 位置：`console/src/components/form/TaskWizard.tsx:174-177` ↔ `platform/services/apiserver/error_mapping.py:86-88`
- 差异：前端判断 `error.code === 'Conflict'` 并读取 `details.task_id`；后端缺省冲突码为 `CONFLICT`（或 `IDEMPOTENCY_CONFLICT`），且 `Conflict` 默认无 `details`。
- 修复：后端幂等冲突抛 `Conflict(code="idempotency_conflict", details=[{task_id}])`（映射为 `IDEMPOTENCY_CONFLICT`）；前端按该码判断。

**AUD-46｜P2（Mock）｜Mock 任务 ID / 可见性偏差**
- 位置：`handlers.ts:228`（`task-xxxxxxxx`）、`handlers.ts:177-181`（列表不按 owner 过滤）↔ `platform/services/apiserver/services/task_service.py:83-85`（employee 仅见本人任务）、真实 ID 为 32 位 hex（`mcp_tools.py:39`）
- 修复：Mock 生成 32 位 hex 并按 owner/租户过滤。

### 3.10 OpenAPI / 文档

**AUD-47｜P2｜Mock OpenAPI 文档与真实规范不一致**
- 位置：`console/src/mocks/openapiSpec.ts:34-99`
- 差异：Mock 仅含 12 条路径（tasks/mcp/pat/credentials/openapi），缺少认证、租户、审计、结算、调度、用量、分发、通知等；且使用 `servers:/api/v1` + `paths:/tasks`，真实 FastAPI 生成的 `paths` 已含 `/api/v1/...` 前缀。示例 `doc` 参数（`source_files/doc_template`）不符合后端 `DocParams`（`input_uris/doc_kind`）。
- 修复：由 FastAPI `/api/v1/openapi.json` 生成并同步到 Mock（构建期快照），避免手写漂移。

**AUD-48｜P2｜健康检查响应字段偏差**
- 位置：`console/src/mocks/handlers.ts:137`（`{status,service}`）↔ `platform/services/apiserver/routers/health.py:13-15`（`{status}`）
- 修复：Mock 去掉多余 `service`，或后端补充服务名（非必要）。

### 3.11 PAT 响应体

**AUD-49｜P0｜POST /auth/pats 响应形状不一致**
- 位置：`console/src/api/types.ts:731-734`、`console/src/api/pats.ts:18-25`、`console/src/components/settings/PatSecretModal.tsx:47` ↔ `platform/services/apiserver/routers/pats.py:99-115`
- 差异：前端期望 `{token, pat:{id,name,...}}`；后端返回扁平 `{id,name,scopes,expires_at,last_used_at,revoked,revoked_at,created_at,token}`。`issue.pat.name`（`PatSecretModal.tsx:47`）访问 `undefined.name`，创建成功后密钥弹窗 **崩溃**。
- 修复：后端返回 `{token, pat: <metadata>}`，或前端适配扁平响应并从顶层取 `name/id`。

**AUD-50｜P2｜PAT 元数据缺 `owner_uid`（列表/吊销）**
- 位置：`console/src/api/types.ts:713-722`（`PersonalAccessToken.owner_uid`）↔ `platform/services/apiserver/routers/pats.py:51-61`
- 差异：后端 `_metadata()` 不含 `owner_uid`（含额外的 `revoked_at`）。列表按 owner 过滤后字段仍缺失；吊销响应同样缺字段。
- 修复：后端补 `owner_uid`（该值服务端已知，非敏感），或前端把 `owner_uid` 改为可选。

---

## 4. 修复优先级排序

### P0（阻断，必须先修）
1. **AUD-09** POST /tasks 移除 body `idempotency_key`（否则无法提交任务）。
2. **AUD-01/02/03/04/06** 认证闭环：dev-login 字段与响应、`/auth/refresh`、`/auth/me` 路径、OAuth2 CSRF 头。
3. **AUD-19** `/tidal/status` 结构统一（Dashboard 崩溃）。
4. **AUD-18** 模板 DTO 统一（任务向导 `roles.join` 崩溃）。
5. **AUD-31** `/mcp/catalog` 返回数组或前端取 `connectors`（MCP 页崩溃）。
6. **AUD-49** `POST /auth/pats` 返回 `{token,pat}` 或前端适配扁平响应（密钥弹窗崩溃）。
7. **AUD-13/14/15/16** 补齐任务事件、日志、产物、上传端点（任务详情核心功能）。
8. **AUD-38** 在补齐后端前，Mock 不得宣称这些能力已存在（测试真实接入前置）。

### P1（功能）
9. AUD-25 租户配额 PATCH、AUD-28 结算 generate 必填、AUD-29 结算事件。
10. AUD-17 队列位置字段、AUD-26 审计字段、AUD-32/33 MCP catalog/tools 字段。
11. AUD-21/22/23 headroom/metrics/usage-top；AUD-10 `q` 搜索；AUD-12 cancel 响应；AUD-05 me 字段；AUD-07 OAuth2 returnTo。
12. AUD-37 PAT scope 集合；AUD-45 幂等冲突错误码；AUD-39～43 Mock 对齐。
13. AUD-20 status warning 语义、AUD-11 Task 字段、AUD-27 Tenant 类型。

### P2（cosmetic / 治理）
14. AUD-08 logout、AUD-24 用量分页、AUD-30 chargeback UI、AUD-34/35/36 MCP outputSchema/形状/路径、AUD-44/46/47/48 Mock 细节。

---

## 5. 覆盖率统计

### 5.1 端点维度（Console 调用 50 条去重端点）

| 分类 | 数量 | 占比 |
|---|---|---|
| 完全对齐 | 20 | 40% |
| 存在但契约不一致 | 17 | 34% |
| 后端缺失 | 13 | 26% |
| **path+method 存在率** | **37** | **74%** |
| **完整契约对齐率** | **20** | **40%** |

按域拆分（前端端点 / 对齐 / 不一致 / 缺失）：

| 域 | 端点 | ✓ | △ | ✗ |
|---|---|---|---|---|
| 认证+PAT | 6 | 0 | 4 | 2 |
| 任务/产物/上传/队列 | 11 | 0 | 5 | 6 |
| 模板 | 1 | 0 | 1 | 0 |
| 仪表盘/用量 | 5 | 1 | 1 | 3 |
| 租户/审计 | 3 | 0 | 2 | 1 |
| 结算 | 4 | 2 | 1 | 1 |
| 凭据/分发/通知 | 8 | 7 | 1 | 0 |
| MCP 自助 | 6 | 4 | 2 | 0 |
| 调度 | 5 | 5 | 0 | 0 |
| OpenAPI | 1 | 1 | 0 | 0 |
| **合计** | **50** | **20** | **17** | **13** |

### 5.2 请求体对齐
- 前端 50 端点中，**1 处阻断性请求体不兼容**（POST /tasks 的 `idempotency_key`，AUD-09），**1 处必填性不兼容**（settlements/generate 的 `tenant_id`，AUD-28），**1 处字段名不兼容**（dev-login `username` vs `uid`，AUD-01）。其余写端点（tasks cancel、credentials、notifications、mcp 配置、scheduling policy/pause、PAT）字段名与类型基本一致。

### 5.3 响应体 / 信封 / 分页
- 信封 `{success,data,error,meta}`：Console 全部按信封解析，后端业务端点统一使用 `envelopes.py`；健康检查、SCIM、MCP JSON-RPC 按设计绕过 → **信封一致**。
- 分页 `meta{total,page,limit}`：后端所有列表端点一致；但前端 `credentials/pats/mcp/settlements/templates` 走 `apiGet` 忽略 meta，`usage.daily` 也忽略 → **分页消费不完整**（AUD-24 等）。
- 响应字段级不一致集中在：认证、任务、模板、tidal status、审计、MCP catalog/tools、PAT（17 端点）。

### 5.4 认证 / 错误码 / MCP
- JWT/PAT `Authorization: Bearer` 注入与后端解析**一致**；但 Console 的 refresh/me/响应形状与后端不兼容（AUD-01～07）。
- 错误码：前端仅按 HTTP 状态做全局提示（一致）；但幂等冲突依赖的 `Conflict` 码与后端 `CONFLICT` 不一致（AUD-45），Mock 错误码整体为异常类名（AUD-44）。
- 平台 MCP 工具：11 个工具与 REST 服务层共用 service，但 4 处输出形状/必填性差异 + 全部缺 `outputSchema`（AUD-34/35）。

---

## 附录 A：后端存在但 Console 未覆盖的端点

以下端点为内部/管理面或尚未接入前端，非本次 Console 缺陷，但属于契约覆盖缺口，建议逐条确认“明确不需要”或补页面/客户端：

- 认证：`POST /auth/dev-token`、`GET /auth/login`、`GET /auth/callback`、`GET /auth/oauth2/login`、`GET /auth/oauth2/callback`、`POST /auth/oauth2/service-token`（浏览器流/内部）
- 租户：`POST /tenants`、`GET /tenants/{id}`、`PUT /tenants/{id}`、`PUT /tenants/{id}/org`
- 模板：`GET /templates/{id}`、`POST /templates`、`PUT /templates/{id}`
- 审计/主权：`GET /audit/verify`、`GET /audit/proof/{entry_id}`、`GET /sovereignty/status`、`GET /data/classes`
- 结算：`POST /settlements/chargeback`
- 凭据：`GET /credentials/{id}/leases`、`POST /credentials/{id}/leases/{lease_id}/renew`、`POST /credentials/leases/revoke-prefix`、`POST /credentials/{id}/approval`
- 组织/授权（E1）：`/org/units*`、`/org/members*`、`/projects/{id}/grants`、`/clearances`
- 策略：`POST /internal/v1/policy/decide`、`POST /api/v1/policy/explain`
- 模型密钥（内部）：`POST /internal/v1/model-keys`、`POST /internal/v1/model-keys/{id}/revoke`
- SCIM（IdP）：`/scim/v2/*`
- 身份同步（内部）：`POST /internal/v1/identity/events`
- MCP 注册表管理（platform-admin）：`/mcp/servers*`（9 条）
- 平台 MCP Server：`GET/POST /mcp/tidal`（JSON-RPC）
- 健康/指标：`/healthz`、`/readyz`、`/metrics`
- 网关/工作器：modelgateway `GET /v1/models`、`POST /v1/chat/completions`；mcpgateway `GET/POST /mcp/{server_name}`；distributor 内部/计划 API；notifier 内部 API；runner 内部 heartbeat/jobs/artifacts/presign；scheduler/watchdog 健康与指标。

## 附录 B：核对过的关键文件

- 契约：`plans/specs/01a-domain-contract.md` §9/§13
- 后端：`platform/services/apiserver/app.py`、`middleware.py`、`envelopes.py`、`error_mapping.py`、`routers/*.py`、`schemas/*.py`、`services/task_service.py`、`services/status_service.py`、`services/mcp_config_service.py`、`mcp_tools.py`、`mcp_catalog.py`、`auth/{deps,jwt,pat,session}.py`
- 前端：`console/src/api/*.ts`、`console/src/auth/*`、`console/src/hooks/*`、`console/src/pages/*`、`console/src/components/{form,mcp,tasks,admin,dashboard}/*`
- Mock：`console/src/mocks/{handlers,mcpHandlers,patHandlers,schedulingHandlers,workflowHandlers,openapiHandlers,openapiSpec}.ts`
- 网关/工作器：`platform/services/{modelgateway,mcpgateway,distributor,notifier,runner,scheduler,watchdog}/*`