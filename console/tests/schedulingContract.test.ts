import { describe, expect, it } from 'vitest';
import type {
  ApiEnvelope,
  IsolationAuditEntry,
  LiveVolume,
  PageMeta,
  SchedulingPauseState,
  SchedulingPolicy,
} from '../src/api/types';
import { tokenStore } from '../src/auth/tokenStore';
import { auditorSession, employeeSession, platformAdminSession, seedSession } from './session';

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

describe('调度策略/隔离审计 API 契约（E7b）', () => {
  it('employee 读取、编辑、暂停调度均被 403 拒绝', async () => {
    seedSession(employeeSession);
    const read = await call<SchedulingPolicy>('/admin/scheduling-policy');
    expect(read.status).toBe(403);
    expect(read.body.error?.code).toBe('FORBIDDEN');

    const write = await call<SchedulingPolicy>('/admin/scheduling-policy', {
      method: 'PUT',
      body: JSON.stringify({ version: 3, priority_bands: [] }),
    });
    expect(write.status).toBe(403);

    const pause = await call<SchedulingPauseState>('/admin/scheduling/pause', {
      method: 'POST',
      body: JSON.stringify({ global: true }),
    });
    expect(pause.status).toBe(403);
  });

  it('platform-admin 可读取策略并按版本递增保存', async () => {
    seedSession(platformAdminSession);
    const read = await call<SchedulingPolicy>('/admin/scheduling-policy');
    expect(read.status).toBe(200);
    expect(read.body.data?.priority_bands.map((band) => band.name)).toEqual(['P0', 'P1', 'P2']);
    expect(read.body.data?.version).toBe(3);

    const current = read.body.data as SchedulingPolicy;
    const saved = await call<SchedulingPolicy>('/admin/scheduling-policy', {
      method: 'PUT',
      body: JSON.stringify({
        ...current,
        volume: { ...current.volume, admission_rate_per_cycle: 600 },
      }),
    });
    expect(saved.status).toBe(200);
    expect(saved.body.data?.version).toBe(4);
    expect(saved.body.data?.volume.admission_rate_per_cycle).toBe(600);
    expect(saved.body.data?.updated_by).toBe('u-platform-admin');
  });

  it('旧版本保存返回 409 Conflict，非法 band 返回 400', async () => {
    seedSession(platformAdminSession);
    const read = await call<SchedulingPolicy>('/admin/scheduling-policy');
    const current = read.body.data as SchedulingPolicy;

    const stale = await call<SchedulingPolicy>('/admin/scheduling-policy', {
      method: 'PUT',
      body: JSON.stringify({ ...current, version: current.version - 1 }),
    });
    expect(stale.status).toBe(409);
    expect(stale.body.error?.code).toBe('CONFLICT');

    const invalid = await call<SchedulingPolicy>('/admin/scheduling-policy', {
      method: 'PUT',
      body: JSON.stringify({
        ...current,
        priority_bands: [{ ...current.priority_bands[0], weight: 0 }],
      }),
    });
    expect(invalid.status).toBe(400);
    expect(invalid.body.error?.code).toBe('VALIDATION_ERROR');
  });

  it('全局暂停后 live 可用名额为 0，恢复后回到默认值', async () => {
    seedSession(platformAdminSession);
    const pause = await call<SchedulingPauseState>('/admin/scheduling/pause', {
      method: 'POST',
      body: JSON.stringify({ global: true }),
    });
    expect(pause.status).toBe(200);
    expect(pause.body.data?.global_paused).toBe(true);

    const pausedLive = await call<LiveVolume>('/scheduling/live');
    expect(pausedLive.body.data?.paused).toBe(true);
    expect(pausedLive.body.data?.available_slots).toBe(0);

    const resume = await call<SchedulingPauseState>('/admin/scheduling/resume', {
      method: 'POST',
      body: JSON.stringify({ global: true }),
    });
    expect(resume.body.data?.global_paused).toBe(false);
    const live = await call<LiveVolume>('/scheduling/live');
    expect(live.body.data?.paused).toBe(false);
    expect(live.body.data?.available_slots).toBe(26);
    expect(live.body.data?.policy_version).toBe(3);
  });

  it('按租户暂停写入 paused_tenants，缺少 global|tenant_id 返回 400', async () => {
    seedSession(platformAdminSession);
    const missing = await call<SchedulingPauseState>('/admin/scheduling/pause', {
      method: 'POST',
      body: JSON.stringify({}),
    });
    expect(missing.status).toBe(400);

    const paused = await call<SchedulingPauseState>('/admin/scheduling/pause', {
      method: 'POST',
      body: JSON.stringify({ tenant_id: 't-team-data' }),
    });
    expect(paused.body.data?.paused_tenants).toContain('t-team-data');

    const resume = await call<SchedulingPauseState>('/admin/scheduling/resume', {
      method: 'POST',
      body: JSON.stringify({ tenant_id: 't-team-data' }),
    });
    expect(resume.body.data?.paused_tenants).not.toContain('t-team-data');
  });

  it('隔离审计仅 platform-admin/auditor 可读，并支持 owner_bind_verified 过滤', async () => {
    seedSession(employeeSession);
    const forbidden = await call<IsolationAuditEntry[]>('/distributions/isolation-audit');
    expect(forbidden.status).toBe(403);

    seedSession(auditorSession);
    const all = await call<IsolationAuditEntry[]>('/distributions/isolation-audit?page=1&limit=20');
    expect(all.status).toBe(200);
    expect(all.body.data?.length).toBeGreaterThan(0);
    const meta = all.body.meta as PageMeta;
    expect(meta.total).toBeGreaterThanOrEqual(all.body.data?.length ?? 0);

    const failed = await call<IsolationAuditEntry[]>(
      '/distributions/isolation-audit?owner_bind_verified=false',
    );
    expect(failed.body.data?.every((row) => row.owner_bind_verified === false)).toBe(true);
    expect(failed.body.data?.length).toBeGreaterThan(0);
  });
});