import { describe, expect, it } from 'vitest';
import type {
  ApiEnvelope,
  CatalogConnector,
  PersonalAccessToken,
  PersonalAccessTokenIssue,
  Task,
  UserConnectorConfig,
} from '../src/api/types';
import { tokenStore } from '../src/auth/tokenStore';
import {
  employeeSession,
  platformAdminSession,
  seedSession,
} from './session';

const ORIGIN = 'http://localhost:3000/api/v1';

interface RawResponse<T> {
  status: number;
  body: ApiEnvelope<T>;
}

async function call<T>(path: string, init: RequestInit = {}): Promise<RawResponse<T>> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(tokenStore.accessToken ? { Authorization: `Bearer ${tokenStore.accessToken}` } : {}),
    ...(init.headers as Record<string, string> | undefined),
  };
  const response = await fetch(`${ORIGIN}${path}`, { ...init, headers });
  const body = (await response.json()) as ApiEnvelope<T>;
  return { status: response.status, body };
}

function taskBody(params: Record<string, unknown>) {
  return JSON.stringify({
    task_type: 'doc',
    title: 'MCP 工具校验任务',
    params,
    priority: 50,
    deadline: new Date(Date.now() + 86_400_000).toISOString(),
  });
}

describe('E6a 自助 MCP/PAT 契约与安全负向', () => {
  it('目录返回 41 个连接器，tool_uid 哈希钉住，未认证 401', async () => {
    seedSession(employeeSession);
    const catalog = await call<CatalogConnector[]>('/mcp/catalog');
    expect(catalog.status).toBe(200);
    expect(catalog.body.data).toHaveLength(41);
    const ids = new Set((catalog.body.data ?? []).map((connector) => connector.id));
    expect(ids.size).toBe(41);
    const gitlab = (catalog.body.data ?? []).find((connector) => connector.id === 'A01');
    if (!gitlab) throw new Error('缺少 A01');
    expect(gitlab.tools.length).toBeGreaterThan(0);
    expect(gitlab.tools[0].tool_uid).toHaveLength(64);
    expect(gitlab.tools.find((tool) => tool.name === 'git.create_mr')?.pinned_status).toBe(
      'CHANGED',
    );

    tokenStore.clear();
    const unauthorized = await call<CatalogConnector[]>('/mcp/catalog');
    expect(unauthorized.status).toBe(401);
  });

  it('我的连接器 owner 强绑定：跨用户 403、凭据用途校验、工具白名单校验', async () => {
    seedSession(employeeSession);
    const created = await call<UserConnectorConfig>('/mcp/my-connectors', {
      method: 'POST',
      body: JSON.stringify({
        connector_id: 'A01',
        credential_id: 'cred-mcp',
        allowed_tools: ['git.get_file'],
        defaults: { branch: 'main' },
      }),
    });
    expect(created.status).toBe(201);
    expect(created.body.data?.owner_uid).toBe('u-employee');
    const configId = created.body.data?.id ?? '';

    const duplicate = await call<UserConnectorConfig>('/mcp/my-connectors', {
      method: 'POST',
      body: JSON.stringify({
        connector_id: 'A01',
        credential_id: 'cred-mcp',
        allowed_tools: ['git.get_file'],
        defaults: {},
      }),
    });
    expect(duplicate.status).toBe(409);

    const invalidTool = await call<UserConnectorConfig>('/mcp/my-connectors', {
      method: 'POST',
      body: JSON.stringify({
        connector_id: 'A02',
        credential_id: 'cred-mcp',
        allowed_tools: ['git.do_everything'],
        defaults: {},
      }),
    });
    expect(invalidTool.status).toBe(400);

    const wrongPurpose = await call<UserConnectorConfig>('/mcp/my-connectors', {
      method: 'POST',
      body: JSON.stringify({
        connector_id: 'A02',
        credential_id: 'cred-git-push',
        allowed_tools: ['git.get_file'],
        defaults: {},
      }),
    });
    expect(wrongPurpose.status).toBe(400);

    seedSession(platformAdminSession);
    const crossGet = await call<UserConnectorConfig>(`/mcp/my-connectors/${configId}`);
    expect(crossGet.status).toBe(403);
    const crossPut = await call<UserConnectorConfig>(`/mcp/my-connectors/${configId}`, {
      method: 'PUT',
      body: JSON.stringify({
        credential_id: 'cred-mcp',
        allowed_tools: ['git.get_file'],
        defaults: {},
      }),
    });
    expect(crossPut.status).toBe(403);
    const crossDelete = await call<UserConnectorConfig>(`/mcp/my-connectors/${configId}`, {
      method: 'DELETE',
    });
    expect(crossDelete.status).toBe(403);

    seedSession(employeeSession);
    const updated = await call<UserConnectorConfig>(`/mcp/my-connectors/${configId}`, {
      method: 'PUT',
      body: JSON.stringify({
        credential_id: 'cred-mcp',
        allowed_tools: ['git.create_mr'],
        defaults: {},
      }),
    });
    expect(updated.status).toBe(200);
    expect(updated.body.data?.allowed_tools).toEqual(['git.create_mr']);

    const invalidUpdate = await call<UserConnectorConfig>(`/mcp/my-connectors/${configId}`, {
      method: 'PUT',
      body: JSON.stringify({
        credential_id: 'cred-mcp',
        allowed_tools: ['git.do_everything'],
        defaults: {},
      }),
    });
    expect(invalidUpdate.status).toBe(400);

    const discovery = await call<{ tools: { name: string; tool_uid: string }[] }>(
      `/mcp/my-connectors/${configId}/tools`,
    );
    expect(discovery.status).toBe(200);
    expect(discovery.body.data?.tools.length).toBe(4);
    expect(discovery.body.data?.tools.every((tool) => tool.tool_uid.length === 64)).toBe(true);

    const list = await call<UserConnectorConfig[]>('/mcp/my-connectors');
    expect(list.body.data).toHaveLength(3);
    expect(list.body.data?.every((config) => config.owner_uid === 'u-employee')).toBe(true);

    const removed = await call<UserConnectorConfig>(`/mcp/my-connectors/${configId}`, {
      method: 'DELETE',
    });
    expect(removed.status).toBe(200);
    const after = await call<UserConnectorConfig[]>('/mcp/my-connectors');
    expect(after.body.data).toHaveLength(2);
  });

  it('任务提交校验 mcp_tools：connector 属本人且 tool ∈ allowed_tools', async () => {
    seedSession(employeeSession);
    const allowed = await call<Task>('/tasks', {
      method: 'POST',
      body: taskBody({
        mcp_tools: [{ connector_id: 'B02', tool: 'wiki.get_page', args: { page_id: 'p-1' } }],
        context_refs: ['mcp://docs/spec-1'],
      }),
    });
    expect(allowed.status).toBe(201);
    expect(allowed.body.data?.params.mcp_tools).toEqual([
      { connector_id: 'B02', tool: 'wiki.get_page', args: { page_id: 'p-1' } },
    ]);

    const notWhitelisted = await call<Task>('/tasks', {
      method: 'POST',
      body: taskBody({
        mcp_tools: [{ connector_id: 'B02', tool: 'wiki.update_page', args: {} }],
      }),
    });
    expect(notWhitelisted.status).toBe(403);
    expect(notWhitelisted.body.error?.code).toBe('FORBIDDEN');

    const unownedConnector = await call<Task>('/tasks', {
      method: 'POST',
      body: taskBody({
        mcp_tools: [{ connector_id: 'A01', tool: 'git.get_file', args: {} }],
      }),
    });
    expect(unownedConnector.status).toBe(403);

    const badArgs = await call<Task>('/tasks', {
      method: 'POST',
      body: taskBody({
        mcp_tools: [{ connector_id: 'B02', tool: 'wiki.get_page', args: [1, 2] }],
      }),
    });
    expect(badArgs.status).toBe(403);

    const badContextRefs = await call<Task>('/tasks', {
      method: 'POST',
      body: taskBody({ context_refs: [1, 2] }),
    });
    expect(badContextRefs.status).toBe(400);
  });

  it('PAT 创建返回明文一次，列表仅元数据；跨用户吊销 403、owner 吊销即时生效', async () => {
    seedSession(employeeSession);
    const before = await call<PersonalAccessToken[]>('/auth/pats');
    expect(before.status).toBe(200);
    expect(before.body.data).toHaveLength(2);
    expect(
      (before.body.data ?? []).every(
        (pat) => pat.owner_uid === 'u-employee' && !('token' in pat) && !('token_hash' in pat),
      ),
    ).toBe(true);

    const created = await call<PersonalAccessTokenIssue>('/auth/pats', {
      method: 'POST',
      body: JSON.stringify({
        name: 'ci-new',
        scopes: ['tasks:read', 'mcp:configure'],
        expires_in_days: 30,
      }),
    });
    expect(created.status).toBe(201);
    const issue = created.body.data;
    if (!issue) throw new Error('缺少 PAT 创建响应');
    expect(issue.token).toMatch(/^pat_u-employee_[0-9a-f]{32}$/);
    expect(issue.pat).not.toHaveProperty('token');
    expect(issue.pat).not.toHaveProperty('token_hash');

    const listAfter = await call<PersonalAccessToken[]>('/auth/pats');
    expect(JSON.stringify(listAfter.body)).not.toContain(issue.token);
    expect((listAfter.body.data ?? []).some((pat) => pat.id === issue.pat.id)).toBe(true);

    const badScope = await call<PersonalAccessTokenIssue>('/auth/pats', {
      method: 'POST',
      body: JSON.stringify({ name: 'bad', scopes: ['admin:*'], expires_in_days: 30 }),
    });
    expect(badScope.status).toBe(400);

    seedSession(platformAdminSession);
    const crossRevoke = await call<PersonalAccessToken>(`/auth/pats/${issue.pat.id}`, {
      method: 'DELETE',
    });
    // 后端按 owner 查找；非 owner 得到 404（不泄露该 PAT 是否存在）。
    expect(crossRevoke.status).toBe(404);

    seedSession(employeeSession);
    const revoked = await call<PersonalAccessToken>(`/auth/pats/${issue.pat.id}`, {
      method: 'DELETE',
    });
    expect(revoked.status).toBe(200);
    expect(revoked.body.data?.revoked).toBe(true);
    const again = await call<PersonalAccessToken>(`/auth/pats/${issue.pat.id}`, {
      method: 'DELETE',
    });
    expect(again.status).toBe(200);
    expect(again.body.data?.revoked).toBe(true);
  });

  it('OpenAPI 文档为原始 3.1 JSON，包含 MCP/PAT 路径与 Bearer 安全方案', async () => {
    const response = await fetch(`${ORIGIN}/openapi.json`);
    expect(response.status).toBe(200);
    const spec = (await response.json()) as {
      openapi: string;
      paths: Record<string, unknown>;
      components: { securitySchemes: Record<string, { type: string; scheme: string }> };
    };
    expect(spec.openapi).toBe('3.1.0');
    expect(spec.paths['/api/v1/mcp/my-connectors']).toBeDefined();
    expect(spec.paths['/api/v1/auth/pats']).toBeDefined();
    expect(spec.components.securitySchemes.bearerAuth).toMatchObject({
      type: 'http',
      scheme: 'bearer',
    });
  });
});