import type {
  IsolationAuditEntry,
  LiveVolume,
  SchedulingPolicy,
} from '../api/types';

const MINUTE = 60_000;

function iso(offsetMs: number): string {
  return new Date(Date.now() + offsetMs).toISOString();
}

/** 默认策略：P0(w100)/P1(w50)/P2(w10)，版本 3（12 §1/§2）。 */
export function createSchedulingPolicy(): SchedulingPolicy {
  return {
    id: 'default',
    priority_bands: [
      {
        name: 'P0',
        weight: 100,
        match: { priority_min: 80 },
        preempt_lower: true,
      },
      {
        name: 'P1',
        weight: 50,
        match: { task_type: 'code_dev' },
        preempt_lower: false,
      },
      { name: 'P2', weight: 10, match: {}, preempt_lower: false },
    ],
    task_type_defaults: {
      code_dev: 1,
      code_eval: 1,
      review: 2,
      doc: 2,
      data: 1,
    },
    bu_weights: { 'data-platform': 1.5, core: 1.0 },
    volume: {
      global_concurrency_cap: 10_000,
      admission_rate_per_cycle: 500,
      cycle_interval_s: 5,
      density_cap_per_node: 96,
      batch_max: 500,
      per_tenant_overrides: {
        't-team-data': { max_concurrent: 50, rate: 20 },
      },
      global_paused: false,
      paused_tenants: [],
    },
    updated_by: 'u-platform-admin',
    updated_at: iso(-60 * MINUTE),
    version: 3,
  };
}

/**
 * 实时量级 fixture。
 * available_slots = min(cap−running, rate, batch_max, floor(headroom×density))。
 */
export function createLiveVolume(): LiveVolume {
  return {
    running: 742,
    admitted: 468,
    queue_depth: 1_390,
    headroom: 0.28,
    available_slots: 26,
    per_tenant_running: {
      't-employee': 128,
      't-team-data': 86,
      't-platform': 40,
      't-team-ai': 210,
      't-team-qa': 278,
    },
    paused: false,
    paused_tenants: [],
    policy_version: 3,
  };
}

/** 隔离审计 fixture：含 3 条 owner 绑定失败记录（跨 owner/前缀）。 */
export function createIsolationAudits(): IsolationAuditEntry[] {
  const rows: Array<Omit<IsolationAuditEntry, 'id' | 'ts'>> = [
    {
      owner_uid: 'u-employee',
      credential_id: 'cred-a1',
      host: 'git.example.com',
      scope: 'team/payments@main',
      owner_bind_verified: true,
      result: 'delivered',
    },
    {
      owner_uid: 'u-team-data',
      credential_id: 'cred-b2',
      host: 'git.example.com',
      scope: 'team/data@main',
      owner_bind_verified: true,
      result: 'delivered',
    },
    {
      owner_uid: 'u-team-ai',
      credential_id: 'cred-c3',
      host: 'artifacts.example.com',
      scope: '/t-team-ai/reports',
      owner_bind_verified: true,
      result: 'delivered',
    },
    {
      owner_uid: 'u-team-qa',
      credential_id: 'cred-d4',
      host: 'git.example.com',
      scope: 'team/qa@dev',
      owner_bind_verified: false,
      result: 'failed',
    },
    {
      owner_uid: 'u-employee',
      credential_id: 'cred-a5',
      host: 'files.example.com',
      scope: '/t-employee/out',
      owner_bind_verified: true,
      result: 'delivered',
    },
    {
      owner_uid: 'u-team-data',
      credential_id: 'cred-b6',
      host: 'git.example.com',
      scope: 'team/data@dev',
      owner_bind_verified: false,
      result: 'failed',
    },
    {
      owner_uid: 'u-team-ai',
      credential_id: 'cred-c7',
      host: 'git.example.com',
      scope: 'team/ai@main',
      owner_bind_verified: true,
      result: 'blocked',
    },
    {
      owner_uid: 'u-team-qa',
      credential_id: 'cred-d8',
      host: 'files.example.com',
      scope: '/t-team-qa/out',
      owner_bind_verified: true,
      result: 'delivered',
    },
    {
      owner_uid: 'u-team-ops',
      credential_id: 'cred-e9',
      host: 'git.example.com',
      scope: 'team/ops@main',
      owner_bind_verified: false,
      result: 'failed',
    },
    {
      owner_uid: 'u-team-ops',
      credential_id: 'cred-e10',
      host: 'artifacts.example.com',
      scope: '/t-team-ops/logs',
      owner_bind_verified: true,
      result: 'delivered',
    },
    {
      owner_uid: 'u-employee',
      credential_id: 'cred-a11',
      host: 'git.example.com',
      scope: 'team/payments@dev',
      owner_bind_verified: true,
      result: 'delivered',
    },
    {
      owner_uid: 'u-team-data',
      credential_id: 'cred-b12',
      host: 'files.example.com',
      scope: '/t-team-data/out',
      owner_bind_verified: true,
      result: 'delivered',
    },
  ];
  return rows.map((row, index) => ({
    ...row,
    id: `audit-row-${index + 1}`,
    ts: iso(-(index + 1) * 7 * MINUTE),
  }));
}