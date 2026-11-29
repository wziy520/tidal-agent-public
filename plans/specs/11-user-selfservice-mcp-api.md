# E6 用户自助 MCP 配置与 API/AI 接入完善

> 目标：让 TidalAgent 成为**用户可自助配置、可通过控制台/API/AI 三种方式使用**的完整服务。
> 补齐基线缺口：用户侧 MCP 连接器自助配置、PAT 个人访问令牌、API 文档/SDK、平台 MCP Server 扩展。
> additive，遵守 01a 契约与 10-enhancements §1 边界原则。

## 0. 实现状态快照（迭代 3 末）

| 能力 | 状态 | 证据 / 剩余缺口 |
|---|---|---|
| 三方式自助（控制台/API/AI） | 已实现 | `test_selfservice_*`、控制台 MCP 页、平台 MCP Server 工具 |
| PAT 个人访问令牌 | 已实现 | 签发/吊销/scope 校验与审计测试 |
| API 文档与 SDK | 已实现 | OpenAPI 导出 + `scripts/sdk_example.py`（ruff 已清零） |
| 平台 MCP Server 扩展 | 已实现 | `tidal_*` 工具集 + IDE 调用 e2e |
| 41 个 MCP 连接器 | 已设计/目录元数据 | 真实 GitLab/Jenkins/Jira/飞书/企微/Harbor adapter 与契约测试仍缺 |

## 1. 用户 MCP 连接器自助配置（D5/D2）

**用户体验**：控制台 `/mcp` 页 → 浏览连接器目录（来自 08-catalog 41 个）→ 启用某连接器 →
绑定自己的凭据（跳 vault 注册）→ 勾选允许的工具 → 保存为「我的连接器」→ 提交任务时选用。

- 目录数据：`GET /api/v1/mcp/catalog`（platform-admin 维护的注册表 + 08-catalog 元数据：名称/类别/协议/认证模型/映射角色/数据敏感级/工具清单）
- 用户配置：`GET/POST /api/v1/mcp/my-connectors`、`GET/PUT/DELETE /api/v1/mcp/my-connectors/{id}`
  （body：connector_id、credential_id（本人 vault）、allowed_tools[]、默认参数）；**owner_uid 强绑定**
- 工具发现：`GET /api/v1/mcp/my-connectors/{id}/tools`（经 mcp-gateway tools/list，tool_uid 哈希钉住）
- 任务选用：TaskCreate.params 增 `mcp_tools: [{connector_id, tool, args}]`、`context_refs`；
  提交校验 connector 属本人且 tool ∈ allowed_tools（ABAC PEP 复用 E1）
- 模型：`UserConnectorConfig(id, owner_uid, connector_id, credential_id, allowed_tools, defaults, created_at)` frozen
- 安全：用户只能配自己的；凭据经 vault 代理不进沙箱；工具白名单 + 哈希钉住；跨用户 403

## 2. PAT 个人访问令牌（D2/D4，API/AI 接入关键）

**用户体验**：控制台 `/settings/api-keys` → 创建 PAT（名称/scope/有效期）→ 显示一次明文 →
用于 REST API（`Authorization: Bearer pat_xxx`）与平台 MCP Server（IDE AI 连接）。

- `POST /api/v1/auth/pats`（创建，返回明文一次，存储哈希）、`GET`（列表元数据）、`DELETE /{id}`（吊销）
- PAT 格式 `pat_<uid>_<random>`，存储 SHA-256 哈希 + scope + expiry + last_used；认证中间件识别 pat_ 前缀→查哈希→注入 uid/role/scope
- scope：`tasks:read/write` `credentials:write` `mcp:configure` `settlements:read` 等最小权限
- 离职/吊销即时失效（联动 E1 revoke_prefix）；审计每次 PAT 使用
- 模型：`PersonalAccessToken(id, owner_uid, name, token_hash, scopes, expires_at, last_used_at, revoked)` frozen

## 3. API 文档与 SDK（D9/D2）

- OpenAPI 增强：每端点 summary/description/示例（FastAPI metadata）；`/api/v1/openapi.json`
- 控制台 `/api-docs` 页：嵌入 Swagger UI（或 Redoc）渲染 OpenAPI；「快速开始」curl + Python 示例
- `scripts/sdk_example.py`：Python 最小 SDK（提交任务→轮询→取产物→分发），PAT 认证
- `scripts/mcp_client_config.json`：IDE MCP client 连接平台 MCP Server 的配置示例（含 PAT）

## 4. 平台 MCP Server 扩展（AI 自助配置，D2）

让 AI 不仅能提交任务，还能帮用户配置：新增工具
`tidal_list_connectors` / `tidal_configure_connector` / `tidal_list_my_connectors` /
`tidal_manage_credential`（注册/吊销，需用户确认）/ `tidal_create_pat` / `tidal_list_pats`。
- PAT 认证（MCP client 用 PAT 连接）；工具复用 REST 服务层；敏感操作（凭据/PAT）二次确认 elicitation
- 连接说明文档：如何在 Claude Code/Cursor/Continue 配置 MCP server 指向 `/mcp/tidal`

## 5. 文件边界与波次

- **E6a 控制台**（console/**，可立即并行）：/mcp 目录浏览+启用+凭据绑定+工具选择页、/settings/api-keys PAT 管理、
  /api-docs 页、提交向导 MCP 工具选择步骤、TS 类型 + MSW handlers + vitest 测试
- **E6b 后端**（integration 完成后，避免 app.py 冲突）：services/apiserver/routers/{mcp_config,pats}.py（新）、
  auth/pat.py（新）、mcp server 工具扩展、UserConnectorConfig/PAT 模型 + PG 迁移、scripts/sdk_example.py、
  scripts/mcp_client_config.json、tests/unit/{mcp_config,pats}/**
- 跨边界：复用 E1 policy client.decide（连接器配置决策）、vault（凭据）、mcp-gateway（工具发现）

## 6. TDD 任务卡（验收）

1. 目录浏览→启用→绑凭据→选工具→保存（owner 绑定，跨用户 403）
2. PAT 创建明文仅一次/哈希存储/scope 校验/吊销即时失效/过期拒绝
3. PAT 认证 REST + MCP 端到端
4. 任务选用 MCP 工具校验（connector 属本人 + tool ∈ allowed_tools）
5. 平台 MCP 新工具往返（AI 配置连接器/凭据/PAT，敏感二次确认）
6. 控制台：MCP 页/PAT 页/api-docs 渲染 + 守卫 + 表单校验
7. OpenAPI 完整 + SDK 示例可运行（mock）
覆盖率≥85%；安全负向（跨用户/过期 PAT/scope 越权/工具越白名单）必测。
