import type {
  Credential,
  DistributionRecord,
  NotificationPreference,
  SettlementEvent,
  SettlementRecord,
  SettlementState,
} from '../api/types';

/** §13 工作流 fixtures：凭据 / 分发 / 结算 / 通知偏好。 */

const MINUTE = 60_000;

function iso(offsetMs: number): string {
  return new Date(Date.now() + offsetMs).toISOString();
}

function minutesAgo(minutes: number): string {
  return iso(-minutes * MINUTE);
}

export function createCredentials(): Credential[] {
  return [
    {
      id: 'cred-git-push',
      owner_uid: 'u-employee',
      purpose: 'git_push',
      host: 'git.example.com',
      scope: { repo: 'team/payments', branch: 'main' },
      status: 'active',
      expires_at: iso(7 * 24 * 60 * MINUTE),
      created_at: minutesAgo(60 * 24 * 20),
      last_used_at: minutesAgo(120),
    },
    {
      id: 'cred-git-clone',
      owner_uid: 'u-employee',
      purpose: 'git_clone',
      host: 'git.corp.example.com',
      scope: { repo: 'team/docs' },
      status: 'active',
      expires_at: iso(30 * 24 * 60 * MINUTE),
      created_at: minutesAgo(60 * 24 * 10),
      last_used_at: null,
    },
    {
      id: 'cred-mcp',
      owner_uid: 'u-employee',
      purpose: 'mcp',
      host: 'mcp.example.com',
      scope: { server: 'docs-search', tools: ['search'] },
      status: 'active',
      expires_at: null,
      created_at: minutesAgo(60 * 24 * 5),
      last_used_at: minutesAgo(60),
    },
    {
      id: 'cred-webhook',
      owner_uid: 'u-employee',
      purpose: 'webhook',
      host: 'webhook.example.com',
      scope: { channel: 'tidal-alerts' },
      status: 'revoked',
      expires_at: null,
      created_at: minutesAgo(60 * 24 * 30),
      last_used_at: minutesAgo(60 * 24 * 3),
    },
  ];
}

function distributionRecord(
  seed: Pick<DistributionRecord, 'id' | 'state' | 'attempts' | 'result_ref' | 'error'> & {
    kind: DistributionRecord['target']['kind'];
    host: string | null;
    repo?: string | null;
    branch?: string | null;
    path_prefix?: string | null;
    webhook_url?: string | null;
    minutesAgoValue: number;
    taskId?: string;
  },
): DistributionRecord {
  return {
    id: seed.id,
    task_id: seed.taskId ?? 'task-loop',
    owner_uid: 'u-employee',
    target: {
      kind: seed.kind,
      host: seed.host,
      repo: seed.repo ?? null,
      branch: seed.branch ?? null,
      create_mr: true,
      mr_title: null,
      path_prefix: seed.path_prefix ?? null,
      webhook_url: seed.webhook_url ?? null,
    },
    state: seed.state,
    attempts: seed.attempts,
    result_ref: seed.result_ref,
    error: seed.error,
    created_at: minutesAgo(seed.minutesAgoValue),
    updated_at: minutesAgo(Math.max(0, seed.minutesAgoValue - 5)),
  };
}

export function createDistributionRecords(): DistributionRecord[] {
  return [
    distributionRecord({
      id: 'rec-pending',
      kind: 'git_push',
      host: 'git.example.com',
      repo: 'team/payments',
      branch: 'main',
      state: 'pending',
      attempts: 0,
      result_ref: null,
      error: null,
      minutesAgoValue: 30,
    }),
    distributionRecord({
      id: 'rec-distributing',
      kind: 'file_sync',
      host: null,
      path_prefix: 'users/u-employee/task-loop',
      state: 'distributing',
      attempts: 1,
      result_ref: null,
      error: null,
      minutesAgoValue: 25,
    }),
    distributionRecord({
      id: 'rec-delivered',
      kind: 'git_push',
      host: 'git.example.com',
      repo: 'team/payments',
      branch: 'main',
      state: 'delivered',
      attempts: 1,
      result_ref: 'https://git.example.com/team/payments/merge_requests/42',
      error: null,
      minutesAgoValue: 20,
    }),
    distributionRecord({
      id: 'rec-failed',
      kind: 'webhook',
      host: 'webhook.example.com',
      webhook_url: 'https://webhook.example.com/tidal/task-loop',
      state: 'failed',
      attempts: 1,
      result_ref: null,
      error: 'webhook 响应 502（重试后仍失败）',
      minutesAgoValue: 15,
    }),
    distributionRecord({
      id: 'rec-conflict',
      kind: 'git_push',
      host: 'git.example.com',
      repo: 'team/payments',
      branch: 'main',
      state: 'conflict_mr',
      attempts: 2,
      result_ref: 'https://git.example.com/team/payments/merge_requests/43',
      error: '目标分支已前进，已创建 MR',
      minutesAgoValue: 10,
    }),
    distributionRecord({
      id: 'rec-succeeded-pending',
      taskId: 'task-succeeded',
      kind: 'git_push',
      host: 'git.example.com',
      repo: 'team/docs',
      branch: 'main',
      state: 'pending',
      attempts: 0,
      result_ref: null,
      error: null,
      minutesAgoValue: 5,
    }),
  ];
}

function periodMonthsAgo(monthsAgo: number): string {
  const now = new Date();
  const date = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - monthsAgo, 1));
  return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, '0')}`;
}

export function currentSettlementPeriod(): string {
  return periodMonthsAgo(0);
}

export function createSettlements(): SettlementRecord[] {
  const created = minutesAgo(60 * 24 * 35);
  return [
    {
      id: 'stl-pending',
      tenant_id: 't-team-data',
      period: periodMonthsAgo(0),
      cpu_hours: 426.5,
      tokens: 9_240_000,
      task_count: 112,
      amount: '1280.00',
      currency: 'CNY',
      state: 'pending',
      confirmed_by: null,
      settled_at: null,
      created_at: minutesAgo(60 * 24 * 3),
      updated_at: minutesAgo(60 * 24 * 3),
    },
    {
      id: 'stl-confirmed',
      tenant_id: 't-team-data',
      period: periodMonthsAgo(1),
      cpu_hours: 812.5,
      tokens: 18_400_000,
      task_count: 214,
      amount: '2437.50',
      currency: 'CNY',
      state: 'confirmed',
      confirmed_by: 'u-tenant-admin',
      settled_at: null,
      created_at: minutesAgo(60 * 24 * 33),
      updated_at: minutesAgo(60 * 24 * 10),
    },
    {
      id: 'stl-settled',
      tenant_id: 't-team-data',
      period: periodMonthsAgo(2),
      cpu_hours: 660,
      tokens: 14_800_000,
      task_count: 180,
      amount: '1980.00',
      currency: 'CNY',
      state: 'settled',
      confirmed_by: 'u-tenant-admin',
      settled_at: minutesAgo(60 * 24 * 40),
      created_at: created,
      updated_at: minutesAgo(60 * 24 * 40),
    },
    {
      id: 'stl-disputed',
      tenant_id: 't-team-fin',
      period: periodMonthsAgo(2),
      cpu_hours: 300,
      tokens: 6_000_000,
      task_count: 80,
      amount: '900.00',
      currency: 'CNY',
      state: 'disputed',
      confirmed_by: 'u-tenant-admin',
      settled_at: null,
      created_at: created,
      updated_at: minutesAgo(60 * 24 * 8),
    },
  ];
}

function settlementEvent(
  settlementId: string,
  from: SettlementState | null,
  to: SettlementState,
  actor: string,
  minutesAgoValue: number,
): SettlementEvent {
  return {
    id: `evt-${settlementId}-${to}-${minutesAgoValue}`,
    settlement_id: settlementId,
    from_state: from,
    to_state: to,
    actor,
    ts: minutesAgo(minutesAgoValue),
  };
}

export function createSettlementEvents(): SettlementEvent[] {
  return [
    settlementEvent('stl-pending', null, 'pending', 'system:settlement', 60 * 24 * 3),
    settlementEvent('stl-confirmed', null, 'pending', 'system:settlement', 60 * 24 * 33),
    settlementEvent('stl-confirmed', 'pending', 'confirmed', 'u-tenant-admin', 60 * 24 * 10),
    settlementEvent('stl-settled', null, 'pending', 'system:settlement', 60 * 24 * 35),
    settlementEvent('stl-settled', 'pending', 'confirmed', 'u-tenant-admin', 60 * 24 * 32),
    settlementEvent('stl-settled', 'confirmed', 'settled', 'u-platform-admin', 60 * 24 * 40),
    settlementEvent('stl-disputed', null, 'pending', 'system:settlement', 60 * 24 * 35),
    settlementEvent('stl-disputed', 'pending', 'confirmed', 'u-tenant-admin', 60 * 24 * 30),
    settlementEvent('stl-disputed', 'confirmed', 'disputed', 'u-tenant-admin', 60 * 24 * 8),
  ];
}

export function createNotificationPreferences(): Record<string, NotificationPreference> {
  return {
    'u-employee': {
      uid: 'u-employee',
      channels: ['inapp', 'email'],
      events: ['task.succeeded', 'task.failed'],
      im_webhook: null,
      email: 'employee@example.com',
    },
    'u-tenant-admin': {
      uid: 'u-tenant-admin',
      channels: ['inapp'],
      events: ['task.failed', 'settlement.confirmed'],
      im_webhook: null,
      email: 'tenant-admin@example.com',
    },
    'u-platform-admin': {
      uid: 'u-platform-admin',
      channels: ['inapp', 'email'],
      events: ['settlement.confirmed', 'settlement.disputed'],
      im_webhook: null,
      email: 'platform@example.com',
    },
  };
}