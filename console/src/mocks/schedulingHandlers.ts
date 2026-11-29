import { http } from 'msw';
import type {
  IsolationAuditResult,
  PageMeta,
  PriorityBand,
  SchedulingPolicy,
  VolumeControl,
} from '../api/types';
import { fail, maybeDelay, requireUser, respondOk } from './httpUtils';
import {
  createIsolationAudits,
  createLiveVolume,
  createSchedulingPolicy,
} from './schedulingFixtures';

let policy: SchedulingPolicy = createSchedulingPolicy();
const isolationRows = createIsolationAudits();

/** vitest 每个用例重置内存策略，保证版本断言稳定。 */
export function resetSchedulingStore(): void {
  policy = createSchedulingPolicy();
}

const POSITIVE_VOLUME_FIELDS = [
  'global_concurrency_cap',
  'admission_rate_per_cycle',
  'cycle_interval_s',
  'density_cap_per_node',
  'batch_max',
] as const;

function validatePolicyBody(body: unknown): string | null {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return '策略体必须是对象';
  const candidate = body as Partial<SchedulingPolicy>;
  if (typeof candidate.version !== 'number') return '缺少策略版本';

  const bands = candidate.priority_bands;
  if (!Array.isArray(bands) || bands.length === 0) return '至少保留一个 Band';
  const names = new Set<string>();
  for (const item of bands) {
    if (!item || typeof item !== 'object') return 'Band 结构不合法';
    const band = item as Partial<PriorityBand>;
    if (typeof band.name !== 'string' || !band.name.trim()) return 'Band 名称不能为空';
    if (names.has(band.name.trim())) return 'Band 名称不能重复';
    names.add(band.name.trim());
    if (typeof band.weight !== 'number' || !Number.isFinite(band.weight) || band.weight <= 0) {
      return '权重必须大于 0';
    }
    if (typeof band.preempt_lower !== 'boolean') return 'preempt_lower 必须是布尔值';
    if (!band.match || typeof band.match !== 'object' || Array.isArray(band.match)) {
      return 'Band match 必须是对象';
    }
  }

  const volume = candidate.volume as Partial<VolumeControl> | undefined;
  if (!volume || typeof volume !== 'object') return '缺少 volume';
  for (const field of POSITIVE_VOLUME_FIELDS) {
    const value = volume[field];
    if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) {
      return `${field} 必须为正数`;
    }
  }
  if (typeof volume.global_paused !== 'boolean') return 'global_paused 必须是布尔值';
  if (!Array.isArray(volume.paused_tenants)) return 'paused_tenants 必须是数组';
  return null;
}

function computeAvailableSlots(snapshot: ReturnType<typeof createLiveVolume>): number {
  if (policy.volume.global_paused) return 0;
  const capRemaining = policy.volume.global_concurrency_cap - snapshot.running;
  const headroomSlots = Math.floor(snapshot.headroom * policy.volume.density_cap_per_node);
  return Math.max(
    0,
    Math.min(
      capRemaining,
      policy.volume.admission_rate_per_cycle,
      policy.volume.batch_max,
      headroomSlots,
    ),
  );
}

function paginate<T>(items: T[], page: number, limit: number): { items: T[]; meta: PageMeta } {
  const safePage = Math.max(1, Number.isFinite(page) ? page : 1);
  const safeLimit = Math.min(100, Math.max(1, Number.isFinite(limit) ? limit : 20));
  const start = (safePage - 1) * safeLimit;
  return {
    items: items.slice(start, start + safeLimit),
    meta: { total: items.length, page: safePage, limit: safeLimit },
  };
}

async function requirePlatformAdmin(request: Request) {
  const user = requireUser(request);
  if (!user) return { error: fail('AUTH_REQUIRED', '未登录或令牌缺失', 401) } as const;
  if (user.role !== 'platform-admin') {
    return { error: fail('FORBIDDEN', '仅平台管理员可编辑调度策略', 403) } as const;
  }
  return { user } as const;
}

export const schedulingHandlers = [
  http.get('*/api/v1/admin/scheduling-policy', async ({ request }) => {
    await maybeDelay();
    const guard = await requirePlatformAdmin(request);
    if ('error' in guard) return guard.error;
    return respondOk(policy);
  }),

  http.put('*/api/v1/admin/scheduling-policy', async ({ request }) => {
    await maybeDelay();
    const guard = await requirePlatformAdmin(request);
    if ('error' in guard) return guard.error;
    const body = (await request.json().catch(() => null)) as Partial<SchedulingPolicy> | null;
    const validationError = validatePolicyBody(body);
    if (validationError || !body) {
      return fail('VALIDATION_ERROR', validationError ?? '策略体不合法', 400);
    }
    if (body.version !== policy.version) {
      return fail(
        'CONFLICT',
        `策略版本冲突（当前 v${policy.version}），请刷新后重试`,
        409,
      );
    }
    policy = {
      ...policy,
      priority_bands: body.priority_bands as PriorityBand[],
      task_type_defaults: body.task_type_defaults ?? {},
      bu_weights: body.bu_weights ?? {},
      volume: body.volume as VolumeControl,
      version: policy.version + 1,
      updated_by: guard.user.uid,
      updated_at: new Date().toISOString(),
    };
    return respondOk(policy);
  }),

  http.get('*/api/v1/scheduling/live', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const snapshot = createLiveVolume();
    return respondOk({
      ...snapshot,
      available_slots: computeAvailableSlots(snapshot),
      paused: policy.volume.global_paused,
      paused_tenants: [...policy.volume.paused_tenants],
      policy_version: policy.version,
    });
  }),

  http.post('*/api/v1/admin/scheduling/:action', async ({ request, params }) => {
    await maybeDelay();
    const guard = await requirePlatformAdmin(request);
    if ('error' in guard) return guard.error;
    const action = String(params.action);
    if (action !== 'pause' && action !== 'resume') {
      return fail('NOT_FOUND', '未知调度操作', 404);
    }
    const body = (await request.json().catch(() => null)) as {
      global?: unknown;
      tenant_id?: unknown;
    } | null;
    const isGlobal = body?.global === true;
    const tenantId = typeof body?.tenant_id === 'string' ? body.tenant_id.trim() : '';
    if (!isGlobal && !tenantId) return fail('VALIDATION_ERROR', '需指定 global 或 tenant_id', 400);
    const paused = action === 'pause';

    if (isGlobal) {
      policy = {
        ...policy,
        volume: { ...policy.volume, global_paused: paused },
      };
    } else {
      const current = policy.volume.paused_tenants;
      const next = paused
        ? current.includes(tenantId)
          ? current
          : [...current, tenantId]
        : current.filter((tenant) => tenant !== tenantId);
      policy = { ...policy, volume: { ...policy.volume, paused_tenants: next } };
    }

    return respondOk({
      global_paused: policy.volume.global_paused,
      paused_tenants: [...policy.volume.paused_tenants],
    });
  }),

  http.get('*/api/v1/distributions/isolation-audit', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    if (!['platform-admin', 'auditor'].includes(user.role)) {
      return fail('FORBIDDEN', '无权访问分发隔离审计', 403);
    }
    const url = new URL(request.url);
    const owner = (url.searchParams.get('owner_uid') ?? '').trim().toLowerCase();
    const result = url.searchParams.get('result');
    const verified = url.searchParams.get('owner_bind_verified');
    const filtered = isolationRows
      .filter((row) => (owner ? row.owner_uid.toLowerCase().includes(owner) : true))
      .filter((row) => (result ? row.result === (result as IsolationAuditResult) : true))
      .filter((row) => (verified ? String(row.owner_bind_verified) === verified : true))
      .sort((a, b) => b.ts.localeCompare(a.ts));
    const { items, meta } = paginate(
      filtered,
      Number(url.searchParams.get('page') ?? 1),
      Number(url.searchParams.get('limit') ?? 20),
    );
    return respondOk(items, meta);
  }),
];