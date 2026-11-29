import { describe, expect, it } from 'vitest';
import type {
  ApiEnvelope,
  AuditEntry,
  Credential,
  LoginResponse,
  PageMeta,
  Task,
  TaskEvent,
  Template,
  Tenant,
  TidalStatus,
} from '../src/api/types';
import { tokenStore } from '../src/auth/tokenStore';
import {
  createAuditEntries,
  createTaskEvents,
  createTasks,
  createTemplates,
  createTenants,
} from '../src/mocks/fixtures';
import { auditorSession, employeeSession, seedSession } from './session';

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

describe('MSW 契约场景与 fixtures 类型同步（TC-15）', () => {
  it('fixtures 满足契约镜像类型', () => {
    const tasks: Task[] = createTasks();
    const events: TaskEvent[] = createTaskEvents();
    const templates: Template[] = createTemplates();
    const tenants: Tenant[] = createTenants();
    const audit: AuditEntry[] = createAuditEntries();
    expect(tasks.every((task) => task.id && task.state && typeof task.priority === 'number')).toBe(true);
    expect(events.every((event) => event.task_id && event.to_state)).toBe(true);
    expect(new Set(templates.map((template) => template.task_type)).size).toBe(5);
    expect(tenants[0].quota.max_concurrent).toBeGreaterThan(0);
    expect(audit[0].hash).toHaveLength(64);
  });

  it('开发态登录返回信封、JWT 与刷新令牌', async () => {
    const { status, body } = await call<LoginResponse>('/auth/dev-login', {
      method: 'POST',
      body: JSON.stringify({ username: 'admin' }),
    });
    expect(status).toBe(200);
    expect(body.success).toBe(true);
    expect(body.error).toBeNull();
    expect(body.data?.user.role).toBe('platform-admin');
    expect(body.data?.access_token.split('.')).toHaveLength(3);
    expect(body.data?.refresh_token).toMatch(/^refresh-/);
  });

  it('任务列表信封带分页 meta 且支持状态筛选', async () => {
    seedSession(employeeSession);
    const { status, body } = await call<Task[]>('/tasks?state=QUEUED&page=1&limit=5');
    expect(status).toBe(200);
    expect(body.success).toBe(true);
    expect(body.data?.every((task) => task.state === 'QUEUED')).toBe(true);
    const meta = body.meta as PageMeta;
    expect(meta.page).toBe(1);
    expect(meta.limit).toBe(5);
    expect(meta.total).toBeGreaterThanOrEqual(body.data?.length ?? 0);
  });

  it('幂等提交：同 body 重放 200，未携带 body idempotency_key，不同 body 冲突 409', async () => {
    seedSession(employeeSession);
    const payload = {
      task_type: 'doc',
      title: '幂等性测试任务',
      params: { source_files: ['s3://bucket/a.docx'], doc_template: '结构化摘要' },
      priority: 50,
      deadline: new Date(Date.now() + 86_400_000).toISOString(),
    };
    const first = await call<Task>('/tasks', {
      method: 'POST',
      body: JSON.stringify(payload),
      headers: { 'Idempotency-Key': 'idem-key-1' },
    });
    expect(first.status).toBe(201);
    expect(first.body.data?.state).toBe('QUEUED');

    const replay = await call<Task>('/tasks', {
      method: 'POST',
      body: JSON.stringify(payload),
      headers: { 'Idempotency-Key': 'idem-key-1' },
    });
    expect(replay.status).toBe(200);
    expect(replay.body.data?.id).toBe(first.body.data?.id);

    const conflict = await call<{ task_id: string }[]>('/tasks', {
      method: 'POST',
      body: JSON.stringify({ ...payload, title: '不同请求体' }),
      headers: { 'Idempotency-Key': 'idem-key-1' },
    });
    expect(conflict.status).toBe(409);
    expect(conflict.body.success).toBe(false);
    expect(conflict.body.error?.code).toBe('IDEMPOTENCY_CONFLICT');
    expect(
      (conflict.body.error as { details?: { task_id?: string }[] } | null)?.details?.[0]?.task_id,
    ).toBe(first.body.data?.id);

    const bodyKey = await call<Task>('/tasks', {
      method: 'POST',
      body: JSON.stringify({ ...payload, idempotency_key: 'idem-key-1' }),
    });
    expect(bodyKey.status).toBe(400);
    expect(bodyKey.body.error?.code).toBe('VALIDATION_ERROR');
  });

  it('400 参数校验、429 配额、404 不存在、409 非法迁移均返回契约错误码', async () => {
    seedSession(employeeSession);
    const missingTitle = await call<Task>('/tasks', {
      method: 'POST',
      body: JSON.stringify({ task_type: 'doc', title: '', params: {}, priority: 50 }),
    });
    expect(missingTitle.status).toBe(400);
    expect(missingTitle.body.error?.code).toBe('VALIDATION_ERROR');

    const quota = await call<Task>('/tasks', {
      method: 'POST',
      body: JSON.stringify({ task_type: 'doc', title: '触发配额', params: {}, priority: 50 }),
    });
    expect(quota.status).toBe(429);
    expect(quota.body.error?.code).toBe('QUOTA_EXCEEDED');

    const notFound = await call<Task>('/tasks/not-exists');
    expect(notFound.status).toBe(404);
    expect(notFound.body.error?.code).toBe('NOT_FOUND');

    const cancelSucceeded = await call<Task>('/tasks/task-succeeded/cancel', { method: 'POST', body: '{}' });
    expect(cancelSucceeded.status).toBe(409);
    expect(cancelSucceeded.body.error?.code).toBe('INVALID_TRANSITION');
  });

  it('取消排队任务推进状态并追加事件', async () => {
    seedSession(employeeSession);
    const cancel = await call<Task>('/tasks/task-queued/cancel', {
      method: 'POST',
      body: JSON.stringify({ reason: '测试取消' }),
    });
    expect(cancel.status).toBe(200);
    expect(cancel.body.data?.state).toBe('CANCELLED');
    const events = await call<TaskEvent[]>('/tasks/task-queued/events');
    const eventList = events.body.data ?? [];
expect(eventList[eventList.length - 1]?.to_state).toBe('CANCELLED');
  });

  it('员工只能列出本人租户，审计员可读审计', async () => {
    seedSession(employeeSession);
    const owned = await call<Tenant[]>('/tenants');
    expect(owned.status).toBe(200);
    expect(owned.body.data?.every((tenant) => tenant.owner_uid === 'u-employee')).toBe(true);

    seedSession(auditorSession);
    const audit = await call<AuditEntry[]>('/audit?page=1&limit=5');
    expect(audit.status).toBe(200);
    expect(audit.body.data).toHaveLength(5);
  });

  it('潮汐状态 headroom 等于各信号裕量最小值', async () => {
    seedSession(employeeSession);
    const { status, body } = await call<TidalStatus>('/tidal/status');
    expect(status).toBe(200);
    const headroom = body.data?.headroom;
    if (!headroom) throw new Error('缺少 headroom');
    const min = Math.min(...Object.values(headroom.margins));
    expect(headroom.headroom).toBeCloseTo(min, 6);
    expect(body.data?.window.state).toBe('OPEN');
    expect(body.data?.summary.queued).toBeGreaterThan(0);
  });

  it('凭据端点只返回元数据，host 白名单外拒绝注册', async () => {
    seedSession(employeeSession);
    const list = await call<Credential[]>('/credentials');
    expect(list.status).toBe(200);
    expect(
      (list.body.data ?? []).every(
        (credential) => !('ciphertext' in credential) && !('dek_wrapped' in credential),
      ),
    ).toBe(true);

    const rejected = await call<Credential>('/credentials', {
      method: 'POST',
      body: JSON.stringify({
        purpose: 'git_push',
        host: 'evil.example.org',
        scope: { repo: 'x/y' },
        secret: 'plaintext-secret',
        ttl_s: 3600,
      }),
    });
    expect(rejected.status).toBe(400);
    expect(rejected.body.error?.code).toBe('VALIDATION_ERROR');

    const accepted = await call<Credential>('/credentials', {
      method: 'POST',
      body: JSON.stringify({
        purpose: 'git_push',
        host: 'git.dept-b.example.com',
        scope: { repo: 'team/svc', branch: 'main' },
        secret: 'plaintext-secret',
        ttl_s: 3600,
      }),
    });
    expect(accepted.status).toBe(201);
    expect(accepted.body.data).not.toHaveProperty('ciphertext');
    expect(accepted.body.data).not.toHaveProperty('dek_wrapped');
  });

  it('日志分块按 tail 截断，产物签名 URL 可用', async () => {
    seedSession(employeeSession);
    const logs = await call<{ lines: string[]; truncated: boolean; cursor: string }>(
      '/tasks/task-loop/logs?tail=5',
    );
    expect(logs.body.data?.lines).toHaveLength(5);
    expect(logs.body.data?.truncated).toBe(true);

    const sign = await call<{ url: string }>(
      '/tasks/task-succeeded/artifacts/sign?path=task-succeeded/structured.md',
    );
    expect(sign.body.data?.url).toContain('https://artifacts.example.com/signed/');
  });
});