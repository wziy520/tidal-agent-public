import { http } from 'msw';
import type {
  CatalogConnector,
  PageMeta,
  SessionUser,
  UserConnectorConfig,
} from '../api/types';
import { createUuid } from '../utils/idempotency';
import { fail, maybeDelay, requireUser, respondOk } from './httpUtils';
import { createCatalog, createUserConnectorConfigs } from './mcpFixtures';
import { findOwnedCredential } from './workflowHandlers';

/**
 * E6a MCP 自助配置 mock（11-user-selfservice §1）：
 * - 目录只读；
 * - 我的连接器 owner_uid 强绑定，跨用户 403；
 * - 凭据必须是本人 active 的 MCP 凭据；
 * - allowed_tools 必须是连接器目录工具的子集；
 * - 工具发现返回 tool_uid 与钉住状态。
 */

let catalog: CatalogConnector[] = createCatalog();
let configs: UserConnectorConfig[] = createUserConnectorConfigs();

export function resetMcpStore(): void {
  catalog = createCatalog();
  configs = createUserConnectorConfigs();
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function findConnector(id: string): CatalogConnector | undefined {
  return catalog.find((connector) => connector.id === id);
}

interface ConfigPayload {
  credential_id: string | null;
  allowed_tools: string[];
  defaults: Record<string, unknown>;
}

interface PayloadError {
  code: string;
  message: string;
  status: number;
}

function parseConfigPayload(
  user: SessionUser,
  connector: CatalogConnector,
  body: Record<string, unknown>,
): { payload: ConfigPayload } | { error: PayloadError } {
  const credentialId = typeof body.credential_id === 'string' ? body.credential_id : '';
  if (credentialId) {
    const credential = findOwnedCredential(user.uid, credentialId);
    if (!credential) {
      return { error: { code: 'CREDENTIAL_FORBIDDEN', message: '凭据不存在或不属于本人', status: 403 } };
    }
    if (credential.status !== 'active') {
      return { error: { code: 'VALIDATION_ERROR', message: '凭据不可用（已吊销或过期）', status: 400 } };
    }
    if (credential.purpose !== 'mcp') {
      return { error: { code: 'VALIDATION_ERROR', message: '仅支持 MCP 用途的 vault 凭据', status: 400 } };
    }
  }

  const rawTools = Array.isArray(body.allowed_tools) ? body.allowed_tools : [];
  const allowedTools = rawTools.filter((tool): tool is string => typeof tool === 'string');
  if (allowedTools.length === 0) {
    return { error: { code: 'VALIDATION_ERROR', message: '至少勾选一个允许的工具', status: 400 } };
  }
  const known = new Set(connector.tools.map((tool) => tool.name));
  const unknown = allowedTools.find((tool) => !known.has(tool));
  if (unknown) {
    return {
      error: { code: 'VALIDATION_ERROR', message: `工具不在连接器目录内：${unknown}`, status: 400 },
    };
  }

  const defaults = body.defaults === undefined ? {} : body.defaults;
  if (!isObject(defaults)) {
    return { error: { code: 'VALIDATION_ERROR', message: 'defaults 必须是对象', status: 400 } };
  }

  return {
    payload: {
      credential_id: credentialId || null,
      allowed_tools: [...new Set(allowedTools)],
      defaults: { ...defaults },
    },
  };
}

function findConfig(id: string): UserConnectorConfig | undefined {
  return configs.find((config) => config.id === id);
}

/**
 * 任务提交复用校验（11-user-selfservice §1）：connector 属本人且 tool ∈ allowed_tools。
 * 返回错误消息；null 表示通过。
 */
export function validateTaskMcpTools(ownerUid: string, raw: unknown): string | null {
  if (raw === undefined || raw === null) return null;
  if (!Array.isArray(raw)) return 'mcp_tools 必须是数组';
  for (const item of raw) {
    if (!isObject(item)) return 'mcp_tools 元素必须是对象';
    const connectorId = item.connector_id;
    const tool = item.tool;
    if (typeof connectorId !== 'string' || typeof tool !== 'string') {
      return 'mcp_tools 元素缺少 connector_id 或 tool';
    }
    if (item.args !== undefined && !isObject(item.args)) return 'mcp_tools.args 必须是对象';
    const config = configs.find(
      (candidate) => candidate.owner_uid === ownerUid && candidate.connector_id === connectorId,
    );
    if (!config) return '连接器未配置或不属于本人';
    if (!config.allowed_tools.includes(tool)) return '工具不在允许的白名单内';
  }
  return null;
}

export const mcpHandlers = [
  http.get('*/api/v1/mcp/catalog', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    return respondOk(catalog, {
      total: catalog.length,
      page: 1,
      limit: catalog.length,
      registered_servers: [],
    } as PageMeta & { registered_servers: string[] });
  }),

  http.get('*/api/v1/mcp/my-connectors', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    return respondOk(configs.filter((config) => config.owner_uid === user.uid));
  }),

  http.post('*/api/v1/mcp/my-connectors', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    if (!isObject(body)) return fail('VALIDATION_ERROR', '请求体必须是对象', 400);
    const connectorId = typeof body.connector_id === 'string' ? body.connector_id : '';
    const connector = findConnector(connectorId);
    if (!connector) return fail('NOT_FOUND', '连接器不存在', 404);
    const duplicate = configs.find(
      (config) => config.owner_uid === user.uid && config.connector_id === connectorId,
    );
    if (duplicate) return fail('CONFLICT', '该连接器已配置，请在「我的连接器」中编辑', 409);

    const parsed = parseConfigPayload(user, connector, body);
    if ('error' in parsed) {
      return fail(parsed.error.code, parsed.error.message, parsed.error.status);
    }
    const now = new Date().toISOString();
    const next: UserConnectorConfig = {
      id: createUuid().replace(/-/g, ''),
      owner_uid: user.uid,
      connector_id: connectorId,
      credential_id: parsed.payload.credential_id,
      allowed_tools: parsed.payload.allowed_tools,
      defaults: parsed.payload.defaults,
      created_at: now,
      updated_at: now,
    };
    configs = [next, ...configs];
    return respondOk(next, null, 201);
  }),

  http.get('*/api/v1/mcp/my-connectors/:id/tools', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const config = findConfig(String(params.id));
    if (!config) return fail('NOT_FOUND', '连接器配置不存在', 404);
    if (config.owner_uid !== user.uid) {
      return fail('CONNECTOR_FORBIDDEN', '无权访问他人的连接器配置', 403);
    }
    const connector = findConnector(config.connector_id);
    if (!connector) return fail('NOT_FOUND', '目录连接器不存在', 404);
    const tools = connector.tools.map((tool) => ({
      ...tool,
      input_schema: {},
      schema_hash: tool.tool_uid,
      state: tool.pinned_status,
      allowed: config.allowed_tools.includes(tool.name),
    }));
    return respondOk({
      config_id: config.id,
      connector_id: connector.id,
      server_name: connector.id.toLowerCase(),
      discovered_at: new Date().toISOString(),
      tools,
      tool_count: tools.length,
    });
  }),

  http.get('*/api/v1/mcp/my-connectors/:id', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const config = findConfig(String(params.id));
    if (!config) return fail('NOT_FOUND', '连接器配置不存在', 404);
    if (config.owner_uid !== user.uid) {
      return fail('CONNECTOR_FORBIDDEN', '无权访问他人的连接器配置', 403);
    }
    return respondOk(config);
  }),

  http.put('*/api/v1/mcp/my-connectors/:id', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const config = findConfig(String(params.id));
    if (!config) return fail('NOT_FOUND', '连接器配置不存在', 404);
    if (config.owner_uid !== user.uid) {
      return fail('CONNECTOR_FORBIDDEN', '无权修改他人的连接器配置', 403);
    }
    const connector = findConnector(config.connector_id);
    if (!connector) return fail('NOT_FOUND', '目录连接器不存在', 404);
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    if (!isObject(body)) return fail('VALIDATION_ERROR', '请求体必须是对象', 400);
    const parsed = parseConfigPayload(user, connector, body);
    if ('error' in parsed) {
      return fail(parsed.error.code, parsed.error.message, parsed.error.status);
    }
    const next: UserConnectorConfig = {
      ...config,
      credential_id: parsed.payload.credential_id,
      allowed_tools: parsed.payload.allowed_tools,
      defaults: parsed.payload.defaults,
      updated_at: new Date().toISOString(),
    };
    configs = configs.map((item) => (item.id === next.id ? next : item));
    return respondOk(next);
  }),

  http.delete('*/api/v1/mcp/my-connectors/:id', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const config = findConfig(String(params.id));
    if (!config) return fail('NOT_FOUND', '连接器配置不存在', 404);
    if (config.owner_uid !== user.uid) {
      return fail('CONNECTOR_FORBIDDEN', '无权删除他人的连接器配置', 403);
    }
    configs = configs.filter((item) => item.id !== config.id);
    return respondOk({ id: config.id, deleted: true });
  }),
];