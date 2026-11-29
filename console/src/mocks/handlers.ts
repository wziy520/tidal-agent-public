import { http, HttpResponse } from 'msw';
import type {
  AuditEntry,
  LoginApiResponse,
  PageMeta,
  Role,
  SessionUser,
  SessionUserDto,
  Task,
  TaskCancelResult,
  TaskEvent,
  TaskState,
  Template,
  TemplateRecord,
  Tenant,
} from '../api/types';
import { CANCELABLE_STATES, TASK_STATES, TASK_TYPES } from '../api/types';
import { createUuid } from '../utils/idempotency';
import { createMockJwt } from '../utils/jwt';
import { fail, maybeDelay, requireUser, respondOk } from './httpUtils';
import { mcpHandlers, resetMcpStore, validateTaskMcpTools } from './mcpHandlers';
import { openapiHandlers } from './openapiHandlers';
import { patHandlers, resetPatStore } from './patHandlers';
import { resetReviewStore, reviewHandlers } from './reviewHandlers';
import { resetSchedulingStore, schedulingHandlers } from './schedulingHandlers';
import { resetWorkflowStore, workflowHandlers } from './workflowHandlers';
import {
  createAuditEntries,
  createHeadroom,
  createMetrics,
  createQuota,
  createQueueSummary,
  createTaskEvents,
  createTasks,
  createTemplates,
  createTenants,
  createUsageDaily,
  createUsageTop,
  createWindowState,
  createWorkflowCatalog,
} from './fixtures';

const MOCK_PAGE_SIZE = 20;

let tasks: Task[] = createTasks();
let events: TaskEvent[] = createTaskEvents();
let templates: Template[] = createTemplates();
let tenants: Tenant[] = createTenants();
let auditEntries: AuditEntry[] = createAuditEntries();
interface IdempotencyEntry {
  taskId: string;
  fingerprint: string;
}
const idempotencyIndex = new Map<string, IdempotencyEntry>();
const refreshSessions = new Map<string, SessionUser>();

/** vitest 每个用例重置内存数据，保证测试隔离。 */
export function resetMockStore(): void {
  tasks = createTasks();
  events = createTaskEvents();
  templates = createTemplates();
  tenants = createTenants();
  auditEntries = createAuditEntries();
  idempotencyIndex.clear();
  refreshSessions.clear();
  resetWorkflowStore();
  resetMcpStore();
  resetPatStore();
  resetReviewStore();
  resetSchedulingStore();
}

function paginate<T>(items: T[], page: number, limit: number): { items: T[]; meta: PageMeta } {
  const safePage = Math.max(1, Number.isFinite(page) ? page : 1);
  const safeLimit = Math.min(200, Math.max(1, Number.isFinite(limit) ? limit : MOCK_PAGE_SIZE));
  const start = (safePage - 1) * safeLimit;
  return {
    items: items.slice(start, start + safeLimit),
    meta: { total: items.length, page: safePage, limit: safeLimit },
  };
}

function roleFor(username: string): Role {
  if (username === 'admin' || username.startsWith('platform')) return 'platform-admin';
  if (username === 'tenant-admin') return 'tenant-admin';
  if (username === 'auditor') return 'auditor';
  return 'employee';
}

function makeUser(username: string): SessionUser {
  const role = roleFor(username);
  const uid = username === 'admin' ? 'u-platform-admin' : `u-${username}`;
  return {
    uid,
    tenantId: role === 'platform-admin' ? 't-platform' : `t-${username}`,
    role,
    displayName: username === 'admin' ? '平台管理员' : username,
  };
}

function toSessionDto(user: SessionUser): SessionUserDto {
  const scopes =
    user.role === 'auditor' ? ['tidal.tasks:read'] : ['tidal.tasks:read', 'tidal.tasks:write'];
  return {
    uid: user.uid,
    tenant_id: user.tenantId,
    role: user.role,
    display_name: user.displayName,
    scopes,
  };
}

function userFromRefreshToken(token: string): SessionUser | null {
  if (!token.startsWith('refresh-')) return null;
  const uid = token.slice('refresh-'.length).split('--')[0];
  if (!uid.startsWith('u-')) return makeUser('employee');
  const username = uid === 'u-platform-admin' ? 'admin' : uid.slice(2);
  return makeUser(username);
}

/** 与后端 `POST /auth/dev-login` 和 `/auth/refresh` 完全一致的响应。 */
function issueLogin(user: SessionUser): LoginApiResponse {
  const accessToken = createMockJwt({
    sub: user.uid,
    'tidal:tenant': user.tenantId,
    'tidal:role': user.role,
    name: user.displayName,
  });
  const refreshToken = `refresh-${user.uid}--${createUuid()}`;
  refreshSessions.set(refreshToken, user);
  return {
    access_token: accessToken,
    refresh_token: refreshToken,
    token_type: 'bearer',
    expires_in: 3600,
    user: toSessionDto(user),
  };
}

function findTask(id: string): Task | undefined {
  return tasks.find((task) => task.id === id);
}

function replaceTask(next: Task): void {
  tasks = tasks.map((task) => (task.id === next.id ? next : task));
}

function addEvent(event: TaskEvent): void {
  events = [...events, event];
}

function queuedPosition(task: Task): number | null {
  if (task.state !== 'QUEUED') return null;
  const queued = tasks
    .filter((item) => item.state === 'QUEUED')
    .sort((a, b) => a.created_at.localeCompare(b.created_at));
  const index = queued.findIndex((item) => item.id === task.id);
  return index >= 0 ? index + 1 : null;
}

function taskRead(task: Task, position?: number | null): Task {
  return { ...task, queue_position: position === undefined ? queuedPosition(task) : position };
}

function canSee(user: SessionUser, task: Task): boolean {
  if (user.role === 'employee') return task.owner_uid === user.uid;
  if (user.role === 'tenant-admin') return task.tenant_id === user.tenantId;
  return true;
}

function canSeeTenant(user: SessionUser, tenant: Tenant): boolean {
  if (user.role === 'platform-admin' || user.role === 'auditor') return true;
  if (user.role === 'tenant-admin') return tenant.id === user.tenantId;
  return tenant.owner_uid === user.uid;
}

function buildLogLines(task: Task): string[] {
  const started = new Date(Date.now() - 120_000).toISOString();
  const lines = [`[${started}] [info] task ${task.id} state=${task.state}`, '正在准备沙箱与依赖…'];
  for (let index = 0; index < 96; index += 1) {
    lines.push(
      `[${new Date(Date.now() - (96 - index) * 1000).toISOString()}] [info] step ${index + 1}/100 处理中`,
    );
  }
  lines.push('\u001b[32m[ok]\u001b[0m checkpoint saved step 3');
  lines.push('日志样例 <script>alert("xss")</script> 应作为纯文本展示');
  return lines;
}

/** 后端 TemplateRecord（GET /templates 权威形状）。 */
function templateToRecord(template: Template): TemplateRecord {
  const major = Number.parseInt(template.version.replace(/^v/, '').split('.')[0] ?? '1', 10);
  return {
    id: template.id,
    scope: template.group,
    tenant_id: template.group === 'platform' ? null : 't-employee',
    name: template.id.replace(/^tpl-/, ''),
    display_name: template.name,
    task_type: template.task_type,
    version: Number.isFinite(major) && major > 0 ? major : 1,
    params_schema: template.params_schema,
    defaults: template.default_params,
    artifact_schema: null,
    checkpoint_unit: 'file',
    est_cpu: 2,
    est_mem_gb: 4,
    est_duration_s: template.est_duration_s,
    trust_level: 'untrusted',
    description: template.description,
    roles: template.roles,
    zero_code: template.zero_code,
    example_params: template.example_params,
    artifacts: template.artifacts,
    sensitivity: template.sensitivity ?? 'internal',
    is_active: true,
    created_by: 'system:seed',
    created_at: new Date(Date.now() - 30 * 86_400_000).toISOString(),
  };
}

function nextAuditSeq(): number {
  return auditEntries.reduce((max, entry) => Math.max(max, entry.seq), 0) + 1;
}

function appendAudit(
  user: SessionUser,
  action: string,
  resourceType: string,
  resourceId: string | null,
  payload: Record<string, unknown>,
): void {
  const seq = nextAuditSeq();
  auditEntries = [
    {
      seq,
      ts: new Date().toISOString(),
      tenant_id: user.tenantId,
      actor: user.uid,
      action,
      resource_type: resourceType,
      resource_id: resourceId,
      payload,
      request_id: createUuid(),
      ip: '127.0.0.1',
      prev_hash: auditEntries[0]?.hash ?? '0'.repeat(64),
      hash: `${seq.toString(16).padStart(8, '0')}${'a'.repeat(56)}`,
    },
    ...auditEntries,
  ];
}

export const handlers = [
  http.get('*/healthz', () => HttpResponse.json({ status: 'ok' })),

  http.post('*/api/v1/auth/dev-login', async ({ request }) => {
    await maybeDelay();
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    const raw = body?.uid ?? body?.username;
    const username = typeof raw === 'string' ? raw.trim() : '';
    if (!username) return fail('VALIDATION_ERROR', '请输入用户名', 400);
    if (username === 'locked') return fail('AUTH_REQUIRED', '用户名或密码错误', 401);
    return respondOk(issueLogin(makeUser(username)));
  }),

  http.post('*/api/v1/auth/refresh', async ({ request }) => {
    await maybeDelay();
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    const refreshToken = typeof body?.refresh_token === 'string' ? body.refresh_token : '';
    const known = refreshSessions.get(refreshToken);
    const user = known ?? userFromRefreshToken(refreshToken);
    if (!user) return fail('TOKEN_INVALID', '刷新令牌无效或已过期', 401);
    refreshSessions.delete(refreshToken);
    return respondOk(issueLogin(user));
  }),

  http.post('*/api/v1/auth/logout', async ({ request }) => {
    await maybeDelay();
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    const refreshToken = typeof body?.refresh_token === 'string' ? body.refresh_token : '';
    if (refreshToken) refreshSessions.delete(refreshToken);
    return respondOk({ logged_out: true });
  }),

  http.get('*/api/v1/auth/me', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    return respondOk(toSessionDto(user));
  }),

  http.get('*/api/v1/tasks', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const url = new URL(request.url);
    const state = url.searchParams.get('state');
    const taskType = url.searchParams.get('task_type');
    const keyword = (url.searchParams.get('q') ?? '').trim().toLowerCase();
    const page = Number(url.searchParams.get('page') ?? 1);
    const limit = Number(url.searchParams.get('limit') ?? MOCK_PAGE_SIZE);
    const filtered = tasks
      .filter((task) => canSee(user, task))
      .filter((task) => (state && TASK_STATES.includes(state as TaskState) ? task.state === state : true))
      .filter((task) => (taskType && TASK_TYPES.includes(taskType as Task['task_type']) ? task.task_type === taskType : true))
      .filter((task) =>
        keyword
          ? task.title.toLowerCase().includes(keyword) ||
            JSON.stringify(task.params).toLowerCase().includes(keyword)
          : true,
      )
      .sort((a, b) => b.created_at.localeCompare(a.created_at));
    const { items, meta } = paginate(filtered, page, limit);
    return respondOk(items.map((task) => taskRead(task)), meta);
  }),

  http.post('*/api/v1/tasks', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      return fail('VALIDATION_ERROR', '请求体必须是对象', 400);
    }
    if ('idempotency_key' in body) {
      return fail('VALIDATION_ERROR', 'idempotency_key 只能通过 Idempotency-Key 头传递', 400);
    }
    const title = typeof body.title === 'string' ? body.title.trim() : '';
    if (title.length < 1 || title.length > 200) {
      return fail('VALIDATION_ERROR', '标题长度必须为 1–200 个字符', 400);
    }
    const taskType = body.task_type;
    if (typeof taskType !== 'string' || !TASK_TYPES.includes(taskType as Task['task_type'])) {
      return fail('VALIDATION_ERROR', '任务类型不合法', 400);
    }
    if (!body.params || typeof body.params !== 'object' || Array.isArray(body.params)) {
      return fail('VALIDATION_ERROR', 'params 必须是对象', 400);
    }
    const params = body.params as Record<string, unknown>;
    const contextRefs = params.context_refs;
    if (
      contextRefs !== undefined &&
      (!Array.isArray(contextRefs) || !contextRefs.every((ref) => typeof ref === 'string'))
    ) {
      return fail('VALIDATION_ERROR', 'context_refs 必须是字符串数组', 400);
    }
    const mcpError = validateTaskMcpTools(user.uid, params.mcp_tools);
    if (mcpError) return fail('FORBIDDEN', mcpError, 403);
    const priority = typeof body.priority === 'number' ? body.priority : 50;
    if (priority < 0 || priority > 100) return fail('VALIDATION_ERROR', '优先级必须位于 0–100', 400);
    if (title.includes('配额')) return fail('QUOTA_EXCEEDED', '租户配额不足，任务保留在本地草稿', 429);

    const keyHeader = request.headers.get('Idempotency-Key');
    const fingerprint = JSON.stringify(body);
    if (keyHeader) {
      const existing = idempotencyIndex.get(keyHeader);
      if (existing) {
        const replay = findTask(existing.taskId);
        if (existing.fingerprint === fingerprint && replay) {
          return HttpResponse.json(
            { success: true, data: taskRead(replay), error: null, meta: null },
            { status: 200, headers: { 'Idempotent-Replayed': 'true' } },
          );
        }
        return fail(
          'IDEMPOTENCY_CONFLICT',
          '相同 Idempotency-Key 已用于不同请求体',
          409,
          [{ task_id: existing.taskId }],
        );
      }
    }

    const now = new Date().toISOString();
    const task: Task = {
      id: createUuid().replace(/-/g, ''),
      tenant_id: user.tenantId,
      owner_uid: user.uid,
      task_type: taskType as Task['task_type'],
      title,
      params,
      priority,
      deadline: typeof body.deadline === 'string' ? body.deadline : null,
      idempotency_key: keyHeader,
      state: 'QUEUED',
      attempts: 0,
      max_attempts: 3,
      checkpoint_uri: null,
      checkpoint_step: 0,
      result_uri: null,
      error: null,
      est_cpu: 2,
      est_mem_gb: 4,
      est_duration_s: 1800,
      tokens_used: 0,
      cpu_seconds: 0,
      created_at: now,
      updated_at: now,
      queued_at: now,
      started_at: null,
      finished_at: null,
    };
    tasks = [task, ...tasks];
    addEvent({
      task_id: task.id,
      from_state: 'DRAFT',
      to_state: 'QUEUED',
      ts: now,
      reason: 'submitted',
      actor: user.uid,
    });
    if (keyHeader) idempotencyIndex.set(keyHeader, { taskId: task.id, fingerprint });
    return respondOk(taskRead(task, 1), null, 201);
  }),

  http.get('*/api/v1/tasks/:id/events', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const taskId = String(params.id);
    const task = findTask(taskId);
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    const list = events
      .filter((event) => event.task_id === taskId)
      .sort((a, b) => a.ts.localeCompare(b.ts));
    return respondOk(list);
  }),

  http.get('*/api/v1/tasks/:id/logs/download', async ({ request, params }) => {
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const task = findTask(String(params.id));
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    return HttpResponse.text(buildLogLines(task).join('\n'), {
      headers: { 'Content-Type': 'text/plain; charset=utf-8' },
    });
  }),

  http.get('*/api/v1/tasks/:id/logs', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const task = findTask(String(params.id));
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    const url = new URL(request.url);
    const tail = Math.min(10_000, Math.max(1, Number(url.searchParams.get('tail') ?? 5000)));
    const all = buildLogLines(task);
    const truncated = all.length > tail;
    const lines = truncated ? all.slice(-tail) : all;
    return respondOk({ lines, truncated, cursor: String(all.length) });
  }),

  http.get('*/api/v1/tasks/:id/artifacts/sign', async ({ request, params }) => {
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const task = findTask(String(params.id));
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    const url = new URL(request.url);
    const path = url.searchParams.get('path') ?? 'artifact.bin';
    return respondOk({ url: `https://artifacts.example.com/signed/${encodeURIComponent(path)}?sig=demo` });
  }),

  http.get('*/api/v1/tasks/:id/artifacts', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const task = findTask(String(params.id));
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    const artifacts =
      task.state === 'SUCCEEDED'
        ? [
            {
              name: 'structured.md',
              path: `${task.id}/structured.md`,
              kind: 'file' as const,
              size: 12_480,
              sha256: '9f2c8f4e7d1a6b3c5e8f0a2d4c6b8e1f3a5c7d9e0b2f4a6c8d1e3f5a7b9c0d2e',
            },
            {
              name: 'summary.json',
              path: `${task.id}/summary.json`,
              kind: 'file' as const,
              size: 2_048,
              sha256: '1a3c5e7f9b0d2f4a6c8e1b3d5f7a9c0e2b4d6f8a1c3e5b7d9f0a2c4e6b8d1f3a',
            },
          ]
        : [];
    const manifest = artifacts.length > 0 ? { version: 'v1', generated_at: task.updated_at } : null;
    return respondOk({ manifest, artifacts, result_uri: task.result_uri });
  }),

  http.post('*/api/v1/tasks/:id/cancel', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const task = findTask(String(params.id));
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    if (!CANCELABLE_STATES.has(task.state)) {
      return fail('INVALID_TRANSITION', '当前状态不允许取消', 409);
    }
    const now = new Date().toISOString();
    const next: Task = {
      ...task,
      state: 'CANCELLED',
      updated_at: now,
      finished_at: now,
      error: '用户取消',
    };
    replaceTask(next);
    addEvent({
      task_id: task.id,
      from_state: task.state,
      to_state: 'CANCELLED',
      ts: now,
      reason: '用户取消',
      actor: user.uid,
    });
    const result: TaskCancelResult = {
      task_id: next.id,
      state: 'CANCELLED',
      already_cancelled: false,
      cancelled_at: now,
    };
    return respondOk(result);
  }),

  http.get('*/api/v1/tasks/:id', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const task = findTask(String(params.id));
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    return respondOk(taskRead(task));
  }),

  http.get('*/api/v1/queue/position/:id', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const task = findTask(String(params.id));
    if (!task || !canSee(user, task)) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    const queued = tasks
      .filter((item) => item.state === 'QUEUED')
      .sort((a, b) => a.created_at.localeCompare(b.created_at));
    const position =
      task.state === 'QUEUED'
        ? Math.max(1, queued.findIndex((item) => item.id === task.id) + 1)
        : 0;
    return respondOk({
      task_id: task.id,
      state: task.state,
      position,
      global_position: position,
      estimated_window_start:
        task.state === 'QUEUED'
          ? new Date(Date.now() + 2 * 3_600_000).toISOString()
          : task.started_at ?? new Date().toISOString(),
    });
  }),

  http.get('*/api/v1/workflows', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const url = new URL(request.url);
    const taskType = url.searchParams.get('task_type');
    const clearance = url.searchParams.get('clearance');
    const q = (url.searchParams.get('q') ?? '').trim().toLowerCase();
    let rows = createWorkflowCatalog();
    if (taskType) rows = rows.filter((row) => row.task_type === taskType);
    if (clearance) rows = rows.filter((row) => row.clearance === clearance);
    if (q) {
      rows = rows.filter(
        (row) =>
          row.id.toLowerCase().includes(q) || row.title.toLowerCase().includes(q),
      );
    }
    const page = Math.max(1, Number(url.searchParams.get('page') ?? 1));
    const limit = Math.min(200, Math.max(1, Number(url.searchParams.get('limit') ?? 50)));
    const start = (page - 1) * limit;
    return respondOk(rows.slice(start, start + limit), {
      total: rows.length,
      page,
      limit,
    });
  }),

  http.get('*/api/v1/workflows/:id', async ({ request, params }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const entry = createWorkflowCatalog().find((row) => row.id === String(params.id));
    if (!entry) return fail('NOT_FOUND', '工作流不存在', 404);
    return respondOk(entry);
  }),

  http.get('*/api/v1/templates', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const url = new URL(request.url);
    const taskType = url.searchParams.get('task_type');
    const list = taskType
      ? templates.filter((template) => template.task_type === taskType)
      : templates;
    const records = list.map(templateToRecord);
    return respondOk(records, { total: records.length, page: 1, limit: records.length });
  }),

  http.get('*/api/v1/tidal/status', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const scenario = new URL(request.url).searchParams.get('scenario');
    const window =
      scenario === 'closed'
        ? createWindowState({
            open: false,
            state: 'CLOSED',
            next_transition: new Date(Date.now() + 8 * 3_600_000).toISOString(),
          })
        : scenario === 'draining'
          ? createWindowState({
              open: false,
              state: 'DRAINING',
              drain_start: new Date(Date.now() + 15 * 60_000).toISOString(),
            })
          : createWindowState();
    const headroom =
      scenario === 'high'
        ? createHeadroom({
            margins: { ttft: 0.85, tpot: 0.78, queue_depth: 0.92, kv_cache: 0.82, cpu: 0.88, mem: 0.9, psi: 0.8 },
            headroom: 0.78,
            admittable: true,
          })
        : createHeadroom();
    return respondOk({
      window,
      headroom: { ...headroom, window_open: window.open },
      summary: createQueueSummary(),
      quota: createQuota(),
    });
  }),

  http.get('*/api/v1/tidal/headroom', async ({ request }) => {
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    return respondOk(createHeadroom());
  }),

  http.get('*/api/v1/tidal/metrics', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const raw = new URL(request.url).searchParams.get('window');
    const window = raw === '6h' || raw === '24h' ? raw : '1h';
    return respondOk(createMetrics(window));
  }),

  http.get('*/api/v1/usage/daily', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const url = new URL(request.url);
    const from = url.searchParams.get('from');
    const to = url.searchParams.get('to');
    const start = from ? Date.parse(`${from}T00:00:00Z`) : undefined;
    const end = to ? Date.parse(`${to}T00:00:00Z`) : undefined;
    const days =
      start !== undefined && end !== undefined
        ? Math.min(366, Math.max(1, Math.round((end - start) / 86_400_000) + 1))
        : 7;
    // 后端按请求的日期区间逐日聚合；mock 以请求区间重新标注日期，
    // 避免浏览器本地时区与 UTC 边界导致少返回一天。
    const base = createUsageDaily(days);
    const rows =
      start !== undefined
        ? base.map((row, index) => ({
            ...row,
            date: new Date(start + index * 86_400_000).toISOString().slice(0, 10),
          }))
        : base;
    const page = Number(url.searchParams.get('page') ?? 1);
    const limit = Number(url.searchParams.get('limit') ?? 200);
    const paged = paginate(rows, page, limit);
    return respondOk(paged.items, paged.meta);
  }),

  http.get('*/api/v1/usage/top', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const limit = Math.min(100, Math.max(1, Number(new URL(request.url).searchParams.get('limit') ?? 10)));
    const all = createUsageTop();
    const scoped =
      user.role === 'platform-admin' || user.role === 'auditor'
        ? all
        : [
            {
              ...all[0],
              tenant_id: user.tenantId,
              display_name: user.displayName,
            },
          ];
    return respondOk(scoped.slice(0, limit));
  }),

  http.post('*/api/v1/uploads', async ({ request }) => {
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const form = await request.formData();
    const file = form.get('file');
    if (!(file instanceof File)) return fail('VALIDATION_ERROR', '缺少文件', 400);
    if (file.size === 0) return fail('VALIDATION_ERROR', 'uploaded file is empty', 400);
    return respondOk(
      {
        uri: `s3://tidal-artifacts/${user.tenantId}/uploads/${createUuid()}/${file.name}`,
      },
      null,
      201,
    );
  }),

  http.get('*/api/v1/tenants', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const url = new URL(request.url);
    const visible = tenants.filter((tenant) => canSeeTenant(user, tenant));
    const { items, meta } = paginate(
      visible,
      Number(url.searchParams.get('page') ?? 1),
      Number(url.searchParams.get('limit') ?? 20),
    );
    return respondOk(items, meta);
  }),

  http.patch('*/api/v1/tenants/:id/quota', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    if (user.role !== 'platform-admin') return fail('FORBIDDEN', '仅平台管理员可修改配额', 403);
    const tenant = tenants.find((item) => item.id === String(params.id));
    if (!tenant) return fail('NOT_FOUND', '租户不存在', 404);
    const body = (await request.json()) as Record<string, unknown>;
    const numbers = ['max_concurrent', 'daily_cpu_hours', 'daily_tokens', 'weight'] as const;
    for (const field of numbers) {
      if (typeof body[field] !== 'number' || body[field] <= 0) {
        return fail('VALIDATION_ERROR', `${field} 必须为正数`, 400);
      }
    }
    const additive = ['storage_gb', 'mcp_calls_per_day', 'egress_gb'] as const;
    for (const field of additive) {
      if (body[field] !== undefined && (typeof body[field] !== 'number' || body[field] < 0)) {
        return fail('VALIDATION_ERROR', `${field} 不能为负数`, 400);
      }
    }
    const next: Tenant = {
      ...tenant,
      quota: {
        max_concurrent: body.max_concurrent as number,
        daily_cpu_hours: body.daily_cpu_hours as number,
        daily_tokens: body.daily_tokens as number,
        weight: body.weight as number,
        storage_gb: (body.storage_gb as number | undefined) ?? tenant.quota.storage_gb,
        mcp_calls_per_day:
          (body.mcp_calls_per_day as number | undefined) ?? tenant.quota.mcp_calls_per_day,
        egress_gb: (body.egress_gb as number | undefined) ?? tenant.quota.egress_gb,
      },
    };
    tenants = tenants.map((item) => (item.id === next.id ? next : item));
    appendAudit(user, 'tenant.updated', 'tenant', next.id, {
      tenant_id: next.id,
      changed_fields: ['quota'],
    });
    return respondOk(next);
  }),

  http.get('*/api/v1/audit', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    if (!['platform-admin', 'auditor'].includes(user.role)) {
      return fail('FORBIDDEN', '无权访问审计日志', 403);
    }
    const url = new URL(request.url);
    const { items, meta } = paginate(
      auditEntries,
      Number(url.searchParams.get('page') ?? 1),
      Number(url.searchParams.get('limit') ?? 20),
    );
    return respondOk(items, meta);
  }),

  ...mcpHandlers,
  ...patHandlers,
  ...reviewHandlers,
  ...openapiHandlers,
  ...workflowHandlers,
  ...schedulingHandlers,
];