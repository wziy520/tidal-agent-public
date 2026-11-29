import { http } from 'msw';
import type {
  Credential,
  CredentialPurpose,
  DistributionRecord,
  NotificationChannel,
  NotificationPreference,
  SettlementEvent,
  SettlementRecord,
  SettlementState,
} from '../api/types';
import { createUuid } from '../utils/idempotency';
import { createTenants } from './fixtures';
import {
  createCredentials,
  createDistributionRecords,
  createNotificationPreferences,
  createSettlementEvents,
  createSettlements,
} from './workflowFixtures';
import { fail, maybeDelay, requireUser, respondOk } from './httpUtils';

/**
 * §13 工作流 mock：凭据、分发、通知偏好、结算。
 * 所有响应保持信封；凭据列表/响应只含元数据，mock 也绝不存储或回传明文。
 */

let credentials: Credential[] = createCredentials();
let distributions: DistributionRecord[] = createDistributionRecords();
let notificationPreferences: Record<string, NotificationPreference> = createNotificationPreferences();
let settlements: SettlementRecord[] = createSettlements();
let settlementEvents: SettlementEvent[] = createSettlementEvents();

export function resetWorkflowStore(): void {
  credentials = createCredentials();
  distributions = createDistributionRecords();
  notificationPreferences = createNotificationPreferences();
  settlements = createSettlements();
  settlementEvents = createSettlementEvents();
}

const PURPOSES: readonly CredentialPurpose[] = [
  'git_push',
  'git_clone',
  'mcp',
  'file_sync',
  'webhook',
];

const HOST_WHITELIST: readonly RegExp[] = [
  /^git\.example\.com$/i,
  /^git\.corp\.example\.com$/i,
  /^git\.[a-z0-9-]+\.example\.com$/i,
  /^mcp\.example\.com$/i,
  /^webhook\.example\.com$/i,
  /^file\.[a-z0-9-]+\.example\.com$/i,
];

const NOTIFICATION_CHANNELS: readonly NotificationChannel[] = ['im', 'email', 'inapp'];

function hostAllowed(host: string): boolean {
  return HOST_WHITELIST.some((pattern) => pattern.test(host));
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isHttpUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

function replaceCredential(next: Credential): void {
  credentials = credentials.map((credential) => (credential.id === next.id ? next : credential));
}

/** E6a：MCP 配置校验复用凭据仓储（仅元数据，不返回密文/明文）。 */
export function findOwnedCredential(ownerUid: string, credentialId: string): Credential | undefined {
  return credentials.find(
    (credential) => credential.id === credentialId && credential.owner_uid === ownerUid,
  );
}

function replaceDistribution(next: DistributionRecord): void {
  distributions = distributions.map((record) => (record.id === next.id ? next : record));
}

function replaceSettlement(next: SettlementRecord): void {
  settlements = settlements.map((record) => (record.id === next.id ? next : record));
}

function pushSettlementEvent(
  settlementId: string,
  from: SettlementState | null,
  to: SettlementState,
  actor: string,
  ts: string,
): void {
  settlementEvents = [
    ...settlementEvents,
    {
      id: `evt-${createUuid().slice(0, 8)}`,
      settlement_id: settlementId,
      from_state: from,
      to_state: to,
      actor,
      ts,
    },
  ];
}

function retriedResultRef(record: DistributionRecord): string {
  const target = record.target;
  if (target.kind === 'git_push' && target.host && target.repo) {
    if (target.create_mr) {
      return `https://${target.host}/${target.repo}/merge_requests/${50 + record.attempts + 1}`;
    }
    return `${String(record.attempts + 1).padStart(40, 'a')}`;
  }
  if (target.kind === 'file_sync') {
    return `s3://tidal-artifacts/${target.path_prefix ?? 'users'}/${record.task_id}.zip`;
  }
  if (target.kind === 'webhook') {
    return `https://webhook.example.com/deliveries/${record.id}`;
  }
  return `console://${record.task_id}`;
}

export const workflowHandlers = [
  http.get('*/api/v1/credentials', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    return respondOk(credentials.filter((credential) => credential.owner_uid === user.uid));
  }),

  http.post('*/api/v1/credentials', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const body = (await request.json()) as Record<string, unknown>;
    const purpose =
      typeof body.purpose === 'string' && PURPOSES.includes(body.purpose as CredentialPurpose)
        ? (body.purpose as CredentialPurpose)
        : null;
    if (!purpose) return fail('VALIDATION_ERROR', 'purpose 不合法', 400);
    const host = typeof body.host === 'string' ? body.host.trim() : '';
    if (!host) return fail('VALIDATION_ERROR', 'host 必填', 400);
    if (!hostAllowed(host)) {
      return fail('VALIDATION_ERROR', 'host 不在白名单内（统一仓或部门自建注册表）', 400);
    }
    const secret = typeof body.secret === 'string' ? body.secret : '';
    if (secret.length < 8) return fail('VALIDATION_ERROR', 'secret 至少 8 个字符', 400);
    if (
      typeof body.ttl_s !== 'number' ||
      !Number.isFinite(body.ttl_s) ||
      body.ttl_s <= 0
    ) {
      return fail('VALIDATION_ERROR', 'ttl_s 必须为正数', 400);
    }
    const scope = isObject(body.scope) ? { ...body.scope } : {};
    const now = new Date();
    const credential: Credential = {
      id: `cred-${createUuid().slice(0, 8)}`,
      owner_uid: user.uid,
      purpose,
      host,
      scope,
      status: 'active',
      expires_at: new Date(now.getTime() + body.ttl_s * 1000).toISOString(),
      created_at: now.toISOString(),
      last_used_at: null,
    };
    credentials = [credential, ...credentials];
    return respondOk(credential, null, 201);
  }),

  http.delete('*/api/v1/credentials/:id', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const credential = credentials.find((item) => item.id === String(params.id));
    if (!credential) return fail('NOT_FOUND', '凭据不存在', 404);
    if (credential.owner_uid !== user.uid && user.role !== 'platform-admin') {
      return fail('FORBIDDEN', '仅 owner 或平台管理员可吊销凭据', 403);
    }
    const next: Credential = { ...credential, status: 'revoked' };
    replaceCredential(next);
    // 后端 DELETE /credentials/{id} 只返回 {id,status}。
    return respondOk({ id: credential.id, status: 'revoked' });
  }),

  http.get('*/api/v1/tasks/:id/distributions', async ({ request, params }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const taskId = String(params.id);
    return respondOk(distributions.filter((record) => record.task_id === taskId));
  }),

  http.post('*/api/v1/distributions/:id/retry', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const record = distributions.find((item) => item.id === String(params.id));
    if (!record) return fail('NOT_FOUND', '分发记录不存在', 404);
    if (record.owner_uid !== user.uid && user.role !== 'platform-admin') {
      return fail('FORBIDDEN', '仅任务 owner 可重试分发', 403);
    }
    if (record.state !== 'failed') {
      return fail('INVALID_TRANSITION', '仅失败的分发记录可重试', 409);
    }
    if (record.attempts >= 3) {
      return fail('INVALID_TRANSITION', '分发重试次数已达上限（3 次）', 409);
    }
    const now = new Date().toISOString();
    const next: DistributionRecord = {
      ...record,
      state: 'delivered',
      attempts: record.attempts + 1,
      result_ref: retriedResultRef(record),
      error: null,
      updated_at: now,
    };
    replaceDistribution(next);
    return respondOk(next);
  }),

  http.get('*/api/v1/notifications/preferences', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const preference = notificationPreferences[user.uid] ?? {
      uid: user.uid,
      channels: ['inapp'] as NotificationChannel[],
      events: ['task.succeeded', 'task.failed'],
      im_webhook: null,
      email: null,
    };
    return respondOk(preference);
  }),

  http.put('*/api/v1/notifications/preferences', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const body = (await request.json()) as Record<string, unknown>;
    if (!Array.isArray(body.channels) || body.channels.length === 0) {
      return fail('VALIDATION_ERROR', '至少选择一个通知渠道', 400);
    }
    const channels = body.channels.filter(
      (channel): channel is NotificationChannel =>
        typeof channel === 'string' && NOTIFICATION_CHANNELS.includes(channel as NotificationChannel),
    );
    if (channels.length === 0) return fail('VALIDATION_ERROR', '通知渠道不合法', 400);
    const events = Array.isArray(body.events)
      ? body.events.filter((event): event is string => typeof event === 'string')
      : [];
    const imWebhook =
      typeof body.im_webhook === 'string' && body.im_webhook.trim().length > 0
        ? body.im_webhook.trim()
        : null;
    if (imWebhook && !isHttpUrl(imWebhook)) {
      return fail('VALIDATION_ERROR', 'im_webhook 仅支持 http/https', 400);
    }
    const email =
      typeof body.email === 'string' && body.email.trim().length > 0 ? body.email.trim() : null;
    if (email && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      return fail('VALIDATION_ERROR', '邮箱格式不正确', 400);
    }
    const preference: NotificationPreference = {
      uid: user.uid,
      channels,
      events,
      im_webhook: imWebhook,
      email,
    };
    notificationPreferences = { ...notificationPreferences, [user.uid]: preference };
    return respondOk(preference);
  }),

  http.get('*/api/v1/settlements', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    if (!['tenant-admin', 'platform-admin'].includes(user.role)) {
      return fail('FORBIDDEN', '无权访问结算中心', 403);
    }
    const period = new URL(request.url).searchParams.get('period');
    const scoped =
      user.role === 'tenant-admin'
        ? settlements.filter((record) => record.tenant_id === user.tenantId)
        : settlements;
    const filtered = period ? scoped.filter((record) => record.period === period) : scoped;
    const sorted = [...filtered].sort(
      (a, b) => b.period.localeCompare(a.period) || a.id.localeCompare(b.id),
    );
    const url = new URL(request.url);
    const page = Math.max(1, Number(url.searchParams.get('page') ?? 1));
    const limit = Math.min(500, Math.max(1, Number(url.searchParams.get('limit') ?? 50)));
    const start = (page - 1) * limit;
    return respondOk(sorted.slice(start, start + limit), {
      total: sorted.length,
      page,
      limit,
    });
  }),

  http.post('*/api/v1/settlements/chargeback', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    if (user.role !== 'platform-admin') {
      return fail('FORBIDDEN', '仅平台管理员可查看 BU 分摊', 403);
    }
    const body = (await request.json()) as Record<string, unknown>;
    const period = typeof body.period === 'string' ? body.period : '';
    if (!/^\d{4}-\d{2}$/.test(period)) {
      return fail('VALIDATION_ERROR', 'period 必须为 YYYY-MM', 400);
    }
    const buByTenant = new Map(
      createTenants().map((tenant) => [
        tenant.id,
        (tenant.bu ?? tenant.org_unit_id ?? 'unassigned').trim() || 'unassigned',
      ]),
    );
    const grouped = new Map<string, SettlementRecord[]>();
    for (const record of settlements.filter((row) => row.period === period)) {
      const bu = buByTenant.get(record.tenant_id) ?? 'unassigned';
      grouped.set(bu, [...(grouped.get(bu) ?? []), record]);
    }
    const lines = [...grouped.entries()]
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([bu, records]) => ({
        bu,
        tenant_count: records.length,
        cpu_hours: records.reduce((sum, record) => sum + record.cpu_hours, 0),
        tokens: records.reduce((sum, record) => sum + record.tokens, 0),
        amount: records
          .reduce((sum, record) => sum + Number(record.amount), 0)
          .toFixed(2),
        currency: records[0].currency,
        settlement_ids: records.map((record) => record.id),
      }));
    return respondOk(
      {
        period,
        currency: lines[0]?.currency ?? 'CNY',
        total_amount: lines
          .reduce((sum, line) => sum + Number(line.amount), 0)
          .toFixed(2),
        lines,
      },
      null,
      201,
    );
  }),

  http.post('*/api/v1/settlements/generate', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    if (user.role !== 'platform-admin') {
      return fail('FORBIDDEN', '仅平台管理员可生成结算单', 403);
    }
    const body = (await request.json()) as Record<string, unknown>;
    const period = typeof body.period === 'string' ? body.period : '';
    if (!/^\d{4}-\d{2}$/.test(period)) {
      return fail('VALIDATION_ERROR', 'period 必须为 YYYY-MM', 400);
    }
    const allTenants = createTenants();
    const requestedTenant =
      typeof body.tenant_id === 'string' && body.tenant_id.length > 0
        ? body.tenant_id
        : null;
    if (requestedTenant && !allTenants.some((tenant) => tenant.id === requestedTenant)) {
      return fail('NOT_FOUND', '租户不存在', 404);
    }
    const targets = requestedTenant
      ? allTenants.filter((tenant) => tenant.id === requestedTenant)
      : allTenants;

    const created: SettlementRecord[] = [];
    const now = new Date().toISOString();
    for (const tenant of targets) {
      const existing = settlements.find(
        (record) => record.tenant_id === tenant.id && record.period === period,
      );
      if (existing) {
        created.push(existing);
        continue;
      }
      const settlement: SettlementRecord = {
        id: createUuid().replace(/-/g, ''),
        tenant_id: tenant.id,
        period,
        cpu_hours: 320.5,
        tokens: 7_100_000,
        task_count: 64,
        amount: '961.50',
        currency: 'CNY',
        state: 'pending',
        confirmed_by: null,
        settled_at: null,
        created_at: now,
        updated_at: now,
      };
      settlements = [settlement, ...settlements];
      pushSettlementEvent(settlement.id, null, 'pending', user.uid, now);
      created.push(settlement);
    }
    return respondOk(requestedTenant ? created[0] : created, null, 201);
  }),

  http.get('*/api/v1/settlements/:id/events', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    if (!['tenant-admin', 'platform-admin'].includes(user.role)) {
      return fail('FORBIDDEN', '无权访问结算中心', 403);
    }
    const settlement = settlements.find((record) => record.id === String(params.id));
    if (!settlement) return fail('NOT_FOUND', '结算单不存在', 404);
    if (user.role === 'tenant-admin' && settlement.tenant_id !== user.tenantId) {
      return fail('NOT_FOUND', '结算单不存在', 404);
    }
    return respondOk(
      settlementEvents
        .filter((event) => event.settlement_id === settlement.id)
        .sort((a, b) => a.ts.localeCompare(b.ts)),
    );
  }),

  http.post('*/api/v1/settlements/:id/:action', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const action = String(params.action);
    if (!['confirm', 'settle', 'dispute'].includes(action)) {
      return fail('NOT_FOUND', '未知的结算操作', 404);
    }
    const settlement = settlements.find((record) => record.id === String(params.id));
    if (!settlement) return fail('NOT_FOUND', '结算单不存在', 404);
    if (user.role === 'tenant-admin' && settlement.tenant_id !== user.tenantId) {
      return fail('NOT_FOUND', '结算单不存在', 404);
    }

    const roleRequired = action === 'settle' ? 'platform-admin' : 'tenant-admin';
    if (user.role !== roleRequired) {
      return fail('FORBIDDEN', `该操作仅 ${roleRequired} 可执行`, 403);
    }

    const valid =
      (action === 'confirm' &&
        (settlement.state === 'pending' || settlement.state === 'disputed')) ||
      (action === 'settle' && settlement.state === 'confirmed') ||
      (action === 'dispute' &&
        (settlement.state === 'pending' || settlement.state === 'confirmed'));
    if (!valid) {
      return fail('INVALID_TRANSITION', '当前结算状态不允许该操作', 409);
    }

    const now = new Date().toISOString();
    const next: SettlementRecord =
      action === 'confirm'
        ? {
            ...settlement,
            state: 'confirmed',
            confirmed_by: user.uid,
            updated_at: now,
          }
        : action === 'settle'
          ? { ...settlement, state: 'settled', settled_at: now, updated_at: now }
          : { ...settlement, state: 'disputed', updated_at: now };
    replaceSettlement(next);
    pushSettlementEvent(next.id, settlement.state, next.state, user.uid, now);
    return respondOk(next);
  }),
];