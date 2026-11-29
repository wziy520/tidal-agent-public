import { describe, expect, it } from 'vitest';
import type {
  ApiEnvelope,
  CatalogConnector,
  LoginApiResponse,
  PersonalAccessToken,
  PersonalAccessTokenIssue,
  SessionUserDto,
  Task,
  TaskArtifactsResponse,
  TaskCancelResult,
  TaskEvent,
  TaskLogChunk,
  TemplateRecord,
  Tenant,
  TidalStatus,
  UsageDailyRow,
} from '../../src/api/types';
import type {
  AdoptionMetrics,
  FeedbackRecord,
  ReviewAction,
  ReviewItem,
  ShowbackMetrics,
  ValueMetrics,
} from '../../src/api/reviewTypes';
import { tokenStore } from '../../src/auth/tokenStore';
import contract from './api-contract.json';
import { platformAdminSession, seedSession, tenantAdminSession } from '../session';

const ORIGIN = 'http://localhost:3000/api/v1';
const schemas = contract.schemas as Record<string, unknown>;
const endpoints = contract.endpoints as Record<string, EndpointSpec>;

interface EndpointSpec {
  data: unknown;
  paginated?: boolean;
}

type Json = Record<string, unknown>;
type ValidationContext = { path: string };

function isObject(value: unknown): value is Json {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function fail(context: ValidationContext, message: string): never {
  throw new Error(`${context.path}: ${message}`);
}

function validate(value: unknown, spec: unknown, context: ValidationContext): void {
  if (typeof spec === 'string') {
    if (spec in schemas && schemas[spec] !== spec) {
      validate(value, schemas[spec], context);
      return;
    }
    const [kind] = spec.split('|');
    if (spec.includes('|') && value === null) return;
    switch (kind) {
      case 'string':
        if (typeof value !== 'string') fail(context, `expected string, got ${typeof value}`);
        return;
      case 'integer':
        if (typeof value !== 'number' || !Number.isInteger(value)) {
          fail(context, `expected integer, got ${JSON.stringify(value)}`);
        }
        return;
      case 'number':
        if (typeof value !== 'number' || !Number.isFinite(value)) {
          fail(context, `expected number, got ${JSON.stringify(value)}`);
        }
        return;
      case 'boolean':
        if (typeof value !== 'boolean') fail(context, 'expected boolean');
        return;
      case 'object':
        if (!isObject(value)) fail(context, 'expected object');
        return;
      case 'array':
        if (!Array.isArray(value)) fail(context, 'expected array');
        return;
      default:
        fail(context, `unknown contract type ${spec}`);
    }
  }
  if (Array.isArray(spec)) {
    fail(context, 'array literal specs are not supported');
  }
  if (isObject(spec)) {
    if ('enum' in spec) {
      const values = spec.enum as unknown[];
      if (!values.includes(value)) {
        fail(context, `expected one of ${JSON.stringify(values)}, got ${JSON.stringify(value)}`);
      }
      return;
    }
    if (spec.type === 'array') {
      if (!Array.isArray(value)) fail(context, 'expected array');
      (value as unknown[]).forEach((item, index) =>
        validate(item, spec.items, { path: `${context.path}[${index}]` }),
      );
      return;
    }
    if (!isObject(value)) fail(context, 'expected object');
    Object.entries(spec).forEach(([key, child]) => {
      validate(value[key], child, { path: `${context.path}.${key}` });
    });
    return;
  }
  fail(context, 'invalid contract spec');
}

async function call<T>(path: string, init: RequestInit = {}): Promise<{ status: number; body: ApiEnvelope<T>; headers: Headers }> {
  const isForm = typeof FormData !== 'undefined' && init.body instanceof FormData;
  const headers: Record<string, string> = {
    ...(isForm ? {} : { 'Content-Type': 'application/json' }),
    ...(tokenStore.accessToken ? { Authorization: `Bearer ${tokenStore.accessToken}` } : {}),
    ...(init.headers as Record<string, string> | undefined),
  };
  const response = await fetch(`${ORIGIN}${path}`, { ...init, headers });
  const body = (await response.json()) as ApiEnvelope<T>;
  return { status: response.status, body, headers: response.headers };
}

function expectContract<T>(
  endpoint: string,
  result: { status: number; body: ApiEnvelope<T>; headers: Headers },
): T {
  const spec = endpoints[endpoint];
  if (!spec) throw new Error(`contract endpoint ${endpoint} missing`);
  expect(result.status, `${endpoint} status`).toBeGreaterThanOrEqual(200);
  expect(result.status, `${endpoint} status`).toBeLessThan(300);
  expect(result.body.success, `${endpoint} success`).toBe(true);
  expect(result.body.error, `${endpoint} error`).toBeNull();
  expect(result.body.data, `${endpoint} data`).not.toBeNull();
  validate(result.body.data, spec.data, { path: `${endpoint}.data` });
  if (spec.paginated) {
    const meta = result.body.meta;
    if (!meta) throw new Error(`${endpoint}.meta missing`);
    expect(Number.isInteger(meta.total), `${endpoint}.meta.total`).toBe(true);
    expect(Number.isInteger(meta.page), `${endpoint}.meta.page`).toBe(true);
    expect(Number.isInteger(meta.limit), `${endpoint}.meta.limit`).toBe(true);
    expect(meta.total, `${endpoint}.meta.total`).toBeGreaterThanOrEqual(
      Array.isArray(result.body.data) ? result.body.data.length : 0,
    );
  }
  return result.body.data as T;
}

describe('三方 API 契约：后端 DTO ↔ TS 类型 ↔ MSW 响应', () => {
  it('认证闭环：dev-login/refresh/me/logout 与 PAT 一次明文', async () => {
    const loginRaw = await call<LoginApiResponse>('/auth/dev-login', {
      method: 'POST',
      body: JSON.stringify({ uid: 'employee' }),
    });
    const login = expectContract<LoginApiResponse>('auth.dev_login', loginRaw);
    // 编译期类型对齐（若后端 DTO 字段改名，TS 会报错）
    const typedUser: SessionUserDto = login.user;
    expect(typedUser.tenant_id).toBe('t-employee');

    const refreshRaw = await call<LoginApiResponse>('/auth/refresh', {
      method: 'POST',
      body: JSON.stringify({ refresh_token: login.refresh_token }),
    });
    const refreshed = expectContract<LoginApiResponse>('auth.refresh', refreshRaw);
    tokenStore.setSession({
      access_token: refreshed.access_token,
      refresh_token: refreshed.refresh_token,
      expires_in: refreshed.expires_in,
      user: {
        uid: refreshed.user.uid,
        tenantId: refreshed.user.tenant_id,
        role: refreshed.user.role,
        displayName: refreshed.user.display_name,
      },
    });

    const me = expectContract<SessionUserDto>(
      'auth.me',
      await call<SessionUserDto>('/auth/me'),
    );
    expect(me.uid).toBe('u-employee');

    expectContract<{ logged_out: boolean }>(
      'auth.logout',
      await call<{ logged_out: boolean }>('/auth/logout', {
        method: 'POST',
        body: JSON.stringify({ refresh_token: refreshed.refresh_token }),
      }),
    );

    // 重新登录后验证 PAT 契约
    const second = expectContract<LoginApiResponse>(
      'auth.dev_login',
      await call<LoginApiResponse>('/auth/dev-login', {
        method: 'POST',
        body: JSON.stringify({ uid: 'employee' }),
      }),
    );
    tokenStore.setSession({
      access_token: second.access_token,
      refresh_token: second.refresh_token,
      expires_in: second.expires_in,
      user: {
        uid: second.user.uid,
        tenantId: second.user.tenant_id,
        role: second.user.role,
        displayName: second.user.display_name,
      },
    });

    const issue = expectContract<PersonalAccessTokenIssue>(
      'auth.pat_create',
      await call<PersonalAccessTokenIssue>('/auth/pats', {
        method: 'POST',
        body: JSON.stringify({
          name: 'contract',
          scopes: ['tasks:read', 'pats:manage', 'credentials:read'],
          expires_in_days: 7,
        }),
      }),
    );
    expect(issue.token).toMatch(/^pat_u-employee_/);

    const listed = expectContract<PersonalAccessToken[]>(
      'auth.pat_list',
      await call<PersonalAccessToken[]>('/auth/pats'),
    );
    expect(listed.some((pat) => pat.id === issue.pat.id && pat.owner_uid === 'u-employee')).toBe(true);
  });

  it('任务全链路：提交(header 幂等)/列表/详情/事件/日志/产物/取消/队列/上传', async () => {
    seedSession(employeeOrThrow());
    const payload = {
      task_type: 'doc',
      title: 'contract alignment task',
      params: { source_files: ['s3://tidal-artifacts/t-employee/a.docx'], doc_template: '结构化摘要' },
      priority: 50,
      deadline: new Date(Date.now() + 86_400_000).toISOString(),
    };
    const created = expectContract<Task>(
      'tasks.create',
      await call<Task>('/tasks', {
        method: 'POST',
        body: JSON.stringify(payload),
        headers: { 'Idempotency-Key': 'contract-key-0001' },
      }),
    );
    const typedTask: Task = created;
    expect(typedTask.id).toMatch(/^[0-9a-f]{32}$/);
    expect(typedTask.idempotency_key).toBe('contract-key-0001');

    expectContract<Task[]>('tasks.list', await call<Task[]>('/tasks?page=1&limit=5&q=contract'));
    expectContract<Task>('tasks.get', await call<Task>(`/tasks/${created.id}`));
    expectContract<TaskEvent[]>(
      'tasks.events',
      await call<TaskEvent[]>(`/tasks/${created.id}/events`),
    );
    expectContract<TaskLogChunk>(
      'tasks.logs',
      await call<TaskLogChunk>(`/tasks/${created.id}/logs?tail=50`),
    );
    expectContract<TaskArtifactsResponse>(
      'tasks.artifacts',
      await call<TaskArtifactsResponse>(`/tasks/${created.id}/artifacts`),
    );
    expectContract<{ url: string }>(
      'tasks.sign',
      await call<{ url: string }>(
        `/tasks/task-succeeded/artifacts/sign?path=${encodeURIComponent('task-succeeded/structured.md')}`,
      ),
    );
    expectContract<TaskCancelResult>(
      'tasks.cancel',
      await call<TaskCancelResult>(`/tasks/${created.id}/cancel`, {
        method: 'POST',
        body: JSON.stringify({ reason: 'contract' }),
      }),
    );
    expectContract<Record<string, unknown>>(
      'queue.position',
      await call<Record<string, unknown>>(`/queue/position/task-queued`),
    );

    // 上传（multipart）由后端契约测试覆盖；jsdom FormData 与 undici fetch
    // 在 vitest 环境不兼容，这里只校验 TS 类型（UploadResult）。
  });

  it('模板、潮汐、用量、租户、审计契约', async () => {
    seedSession(employeeOrThrow());
    expectContract<TemplateRecord[]>('templates.list', await call<TemplateRecord[]>('/templates'));
    const status = expectContract<TidalStatus>('tidal.status', await call<TidalStatus>('/tidal/status'));
    expect(['OPEN', 'CLOSED', 'DRAINING']).toContain(status.window.state);
    expectContract<Record<string, unknown>>('tidal.headroom', await call<Record<string, unknown>>('/tidal/headroom'));
    expectContract<Record<string, unknown>[]>(
      'tidal.metrics',
      await call<Record<string, unknown>[]>('/tidal/metrics?window=1h'),
    );
    expectContract<UsageDailyRow[]>(
      'usage.daily',
      await call<UsageDailyRow[]>('/usage/daily?page=1&limit=10'),
    );
    expectContract<Record<string, unknown>[]>('usage.top', await call<Record<string, unknown>[]>('/usage/top?limit=5'));

    seedSession(platformAdminSession);
    const tenants = expectContract<Tenant[]>('tenants.list', await call<Tenant[]>('/tenants'));
    const target = tenants[0];
    const updated = expectContract<Tenant>(
      'tenants.patch_quota',
      await call<Tenant>(`/tenants/${encodeURIComponent(target.id)}/quota`, {
        method: 'PATCH',
        body: JSON.stringify({ ...target.quota, max_concurrent: target.quota.max_concurrent + 1 }),
      }),
    );
    expect(updated.quota.max_concurrent).toBe(target.quota.max_concurrent + 1);
    expectContract<Record<string, unknown>[]>(
      'audit.list',
      await call<Record<string, unknown>[]>('/audit?page=1&limit=5'),
    );
  });

  it('结算、凭据、通知、MCP 自助、调度契约', async () => {
    seedSession(tenantAdminSession);
    expectContract<Record<string, unknown>[]>(
      'settlements.list',
      await call<Record<string, unknown>[]>('/settlements'),
    );

    seedSession(platformAdminSession);
    const generated = expectContract<Record<string, unknown>>(
      'settlements.generate',
      await call<Record<string, unknown>>('/settlements/generate', {
        method: 'POST',
        body: JSON.stringify({ period: '2026-11', tenant_id: 't-team-fin' }),
      }),
    );
    expectContract<Record<string, unknown>[]>(
      'settlements.events',
      await call<Record<string, unknown>[]>(`/settlements/${String(generated.id)}/events`),
    );

    seedSession(employeeOrThrow());
    expectContract<Record<string, unknown>[]>(
      'credentials.list',
      await call<Record<string, unknown>[]>('/credentials'),
    );
    const createdCredential = expectContract<Record<string, unknown>>(
      'credentials.create',
      await call<Record<string, unknown>>('/credentials', {
        method: 'POST',
        body: JSON.stringify({
          purpose: 'git_clone',
          host: 'git.example.com',
          scope: { repo: 'team/svc' },
          secret: 'plaintext-secret',
          ttl_s: 3600,
        }),
      }),
    );
    expectContract<Record<string, unknown>>(
      'credentials.delete',
      await call<Record<string, unknown>>(`/credentials/${String(createdCredential.id)}`, {
        method: 'DELETE',
      }),
    );

    expectContract<Record<string, unknown>>(
      'notifications.get',
      await call<Record<string, unknown>>('/notifications/preferences'),
    );
    expectContract<Record<string, unknown>>(
      'notifications.put',
      await call<Record<string, unknown>>('/notifications/preferences', {
        method: 'PUT',
        body: JSON.stringify({
          channels: ['inapp'],
          events: ['task.succeeded'],
          im_webhook: null,
          email: null,
        }),
      }),
    );

    const catalog = expectContract<CatalogConnector[]>(
      'mcp.catalog',
      await call<CatalogConnector[]>('/mcp/catalog'),
    );
    const config = expectContract<Record<string, unknown>>(
      'mcp.config_create',
      await call<Record<string, unknown>>('/mcp/my-connectors', {
        method: 'POST',
        body: JSON.stringify({
          connector_id: 'A01',
          credential_id: null,
          allowed_tools: ['git.get_file'],
          defaults: {},
        }),
      }),
    );
    expectContract<Record<string, unknown>[]>(
      'mcp.config_list',
      await call<Record<string, unknown>[]>('/mcp/my-connectors'),
    );
    expectContract<Record<string, unknown>>(
      'mcp.config_update',
      await call<Record<string, unknown>>(`/mcp/my-connectors/${String(config.id)}`, {
        method: 'PUT',
        body: JSON.stringify({
          credential_id: null,
          allowed_tools: ['git.get_file', 'git.list_repos'],
          defaults: {},
        }),
      }),
    );
    expectContract<Record<string, unknown>>(
      'mcp.config_delete',
      await call<Record<string, unknown>>(`/mcp/my-connectors/${String(config.id)}`, {
        method: 'DELETE',
      }),
    );
    expect(catalog.length).toBe(41);

    seedSession(platformAdminSession);
    const policy = expectContract<Record<string, unknown>>(
      'scheduling.policy_get',
      await call<Record<string, unknown>>('/admin/scheduling-policy'),
    );
    expectContract<Record<string, unknown>>(
      'scheduling.policy_put',
      await call<Record<string, unknown>>('/admin/scheduling-policy', {
        method: 'PUT',
        body: JSON.stringify(policy),
      }),
    );
    expectContract<Record<string, unknown>>('scheduling.live', await call<Record<string, unknown>>('/scheduling/live'));
    expectContract<Record<string, unknown>>(
      'scheduling.pause',
      await call<Record<string, unknown>>('/admin/scheduling/pause', {
        method: 'POST',
        body: JSON.stringify({ global: true }),
      }),
    );
    expectContract<Record<string, unknown>>(
      'scheduling.resume',
      await call<Record<string, unknown>>('/admin/scheduling/resume', {
        method: 'POST',
        body: JSON.stringify({ global: true }),
      }),
    );
  });

  it('审核工作台、用户反馈与度量契约（Spec 15）', async () => {
    seedSession(employeeOrThrow());
    const queue = expectContract<ReviewItem[]>(
      'review.queue',
      await call<ReviewItem[]>('/review/queue?state=pending&page=1&limit=10'),
    );
    expect(queue.length).toBeGreaterThan(0);
    expect(queue.every((item) => item.owner_uid === 'u-employee')).toBe(true);

    expectContract<ReviewItem>(
      'review.detail',
      await call<ReviewItem>('/review/task-review-high'),
    );

    const adopted = expectContract<ReviewAction>(
      'review.adopt',
      await call<ReviewAction>('/review/task-review-high/adopt', {
        method: 'POST',
        body: JSON.stringify({}),
      }),
    );
    expect(adopted.review_state).toBe('adopted');

    const rejected = expectContract<ReviewAction>(
      'review.reject',
      await call<ReviewAction>('/review/task-review-medium/reject', {
        method: 'POST',
        body: JSON.stringify({ feedback: '契约驳回：补充边界用例', rerun: false }),
      }),
    );
    expect(rejected.review_state).toBe('rejected');

    const edited = expectContract<ReviewAction>(
      'review.adopt_edits',
      await call<ReviewAction>('/review/task-review-low/adopt-with-edits', {
        method: 'POST',
        body: JSON.stringify({ edited_artifact: '# 人工修订后的产物' }),
      }),
    );
    expect(edited.review_state).toBe('adopted_edited');

    const feedbackPayload = {
      time_saved_hours: 2.5,
      quality_rating: 5,
      usefulness: 4,
      suggestions: '契约对齐反馈',
    };
    const created = expectContract<FeedbackRecord>(
      'feedback.create',
      await call<FeedbackRecord>('/tasks/task-review-high/feedback', {
        method: 'POST',
        body: JSON.stringify(feedbackPayload),
      }),
    );
    expect(created.task_id).toBe('task-review-high');
    expect(created.quality_rating).toBe(5);

    const read = expectContract<FeedbackRecord>(
      'feedback.get',
      await call<FeedbackRecord>('/tasks/task-review-high/feedback'),
    );
    expect(read.id).toBe(created.id);

    const adoption = expectContract<AdoptionMetrics>(
      'metrics.adoption',
      await call<AdoptionMetrics>('/metrics/adoption?period=2026-11'),
    );
    expect(adoption.adoption_rate).toBeGreaterThanOrEqual(0);
    expect(adoption.trend.length).toBeGreaterThan(0);

    const value = expectContract<ValueMetrics>(
      'metrics.value',
      await call<ValueMetrics>('/metrics/value?period=2026-11'),
    );
    expect(value.task_count).toBeGreaterThan(0);

    const showback = expectContract<ShowbackMetrics>(
      'metrics.showback',
      await call<ShowbackMetrics>('/metrics/showback?period=2026-11'),
    );
    expect(showback.departments.length).toBeGreaterThan(0);
  });
});

function employeeOrThrow() {
  return {
    uid: 'u-employee',
    tenantId: 't-employee',
    role: 'employee' as const,
    displayName: '员工小王',
  };
}