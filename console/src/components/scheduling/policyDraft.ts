import type {
  PriorityBand,
  SchedulingPolicy,
  TaskType,
  TenantVolume,
  VolumeControl,
} from '../../api/types';
import { TASK_TYPES } from '../../api/types';
import { t } from '../../i18n';

/** 16 位整数边界内的量级字段；滑杆与数字输入共用同一份契约。 */
export const VOLUME_LIMITS = {
  global_concurrency_cap: { min: 1, max: 100_000 },
  admission_rate_per_cycle: { min: 1, max: 10_000 },
  cycle_interval_s: { min: 1, max: 3_600 },
  density_cap_per_node: { min: 1, max: 1_000 },
  batch_max: { min: 1, max: 10_000 },
} as const;

export type VolumeNumericField = keyof typeof VOLUME_LIMITS;

export interface TenantOverrideDraft {
  tenant: string;
  max_concurrent: number;
  rate: number;
}

export interface BuWeightDraft {
  bu: string;
  weight: number;
}

/** 编辑态量级：per_tenant_overrides 用数组保存，避免空 key 在 Record 中丢失。 */
export interface VolumeDraft {
  global_concurrency_cap: number;
  admission_rate_per_cycle: number;
  cycle_interval_s: number;
  density_cap_per_node: number;
  batch_max: number;
  global_paused: boolean;
  paused_tenants: string[];
  overrides: TenantOverrideDraft[];
}

export interface PolicyDraft {
  priority_bands: PriorityBand[];
  task_type_defaults: Partial<Record<TaskType, number>>;
  bu_weights: BuWeightDraft[];
  volume: VolumeDraft;
}

export interface PolicyIssue {
  path: string;
  message: string;
}

export function clampVolumeValue(field: VolumeNumericField, value: number): number {
  const limits = VOLUME_LIMITS[field];
  if (!Number.isFinite(value)) return limits.min;
  return Math.min(limits.max, Math.max(limits.min, Math.round(value)));
}

/** 契约 policy → 编辑器 draft（深拷贝，避免修改服务端快照）。 */
export function policyToDraft(policy: SchedulingPolicy): PolicyDraft {
  return {
    priority_bands: policy.priority_bands.map((band) => ({
      ...band,
      match: { ...band.match },
    })),
    task_type_defaults: { ...policy.task_type_defaults },
    bu_weights: Object.entries(policy.bu_weights).map(([bu, weight]) => ({ bu, weight })),
    volume: {
      global_concurrency_cap: policy.volume.global_concurrency_cap,
      admission_rate_per_cycle: policy.volume.admission_rate_per_cycle,
      cycle_interval_s: policy.volume.cycle_interval_s,
      density_cap_per_node: policy.volume.density_cap_per_node,
      batch_max: policy.volume.batch_max,
      global_paused: policy.volume.global_paused,
      paused_tenants: [...policy.volume.paused_tenants],
      overrides: Object.entries(policy.volume.per_tenant_overrides).map(([tenant, value]) => ({
        tenant,
        max_concurrent: value.max_concurrent,
        rate: value.rate,
      })),
    },
  };
}

function overridesToRecord(
  overrides: TenantOverrideDraft[],
): Record<string, TenantVolume> {
  return overrides.reduce<Record<string, TenantVolume>>((result, row) => {
    const tenant = row.tenant.trim();
    if (!tenant) return result;
    return { ...result, [tenant]: { max_concurrent: row.max_concurrent, rate: row.rate } };
  }, {});
}

function buWeightsToRecord(rows: BuWeightDraft[]): Record<string, number> {
  return rows.reduce<Record<string, number>>((result, row) => {
    const bu = row.bu.trim();
    if (!bu) return result;
    return { ...result, [bu]: row.weight };
  }, {});
}

/** 编辑器 draft → 契约 policy；identity 字段沿用服务端快照。 */
export function draftToPolicy(draft: PolicyDraft, base: SchedulingPolicy): SchedulingPolicy {
  const volume: VolumeControl = {
    global_concurrency_cap: draft.volume.global_concurrency_cap,
    admission_rate_per_cycle: draft.volume.admission_rate_per_cycle,
    cycle_interval_s: draft.volume.cycle_interval_s,
    density_cap_per_node: draft.volume.density_cap_per_node,
    batch_max: draft.volume.batch_max,
    // 暂停状态由 pause/resume 端点独立管理，保存策略不得覆盖服务端状态。
    global_paused: base.volume.global_paused,
    paused_tenants: [...base.volume.paused_tenants],
    per_tenant_overrides: overridesToRecord(draft.volume.overrides),
  };
  return {
    ...base,
    priority_bands: draft.priority_bands.map((band) => ({
      ...band,
      name: band.name.trim(),
      match: { ...band.match },
    })),
    task_type_defaults: { ...draft.task_type_defaults },
    bu_weights: buWeightsToRecord(draft.bu_weights),
    volume,
  };
}

function validateVolume(volume: VolumeDraft, issues: PolicyIssue[]): void {
  (Object.keys(VOLUME_LIMITS) as VolumeNumericField[]).forEach((field) => {
    const value = volume[field];
    const limits = VOLUME_LIMITS[field];
    if (!Number.isFinite(value) || value < limits.min || value > limits.max) {
      issues.push({ path: `volume.${field}`, message: t('scheduling.volume.range') });
    }
  });

  const tenants = new Set<string>();
  volume.overrides.forEach((row, index) => {
    const tenant = row.tenant.trim();
    if (!tenant || tenants.has(tenant)) {
      issues.push({
        path: `volume.overrides.${index}.tenant`,
        message: t('scheduling.volume.tenantRequired'),
      });
    } else {
      tenants.add(tenant);
    }
    if (!Number.isFinite(row.max_concurrent) || row.max_concurrent <= 0) {
      issues.push({
        path: `volume.overrides.${index}.max_concurrent`,
        message: t('scheduling.volume.positive'),
      });
    }
    if (!Number.isFinite(row.rate) || row.rate <= 0) {
      issues.push({
        path: `volume.overrides.${index}.rate`,
        message: t('scheduling.volume.positive'),
      });
    }
  });
}

/** 保存前统一校验；返回空数组才允许 PUT。 */
export function validateDraft(draft: PolicyDraft): PolicyIssue[] {
  const issues: PolicyIssue[] = [];
  if (draft.priority_bands.length === 0) {
    issues.push({ path: 'priority_bands', message: t('scheduling.bands.atLeastOne') });
  }

  const names = new Set<string>();
  draft.priority_bands.forEach((band, index) => {
    const name = band.name.trim();
    if (!name) {
      issues.push({ path: `bands.${index}.name`, message: t('scheduling.bands.emptyName') });
    } else if (names.has(name)) {
      issues.push({ path: `bands.${index}.name`, message: t('scheduling.bands.duplicateName') });
    } else {
      names.add(name);
    }
    if (!Number.isFinite(band.weight) || band.weight <= 0) {
      issues.push({ path: `bands.${index}.weight`, message: t('scheduling.bands.weightPositive') });
    }
    const priorityMin = band.match.priority_min;
    if (
      priorityMin !== undefined &&
      (!Number.isInteger(priorityMin) || priorityMin < 0 || priorityMin > 100)
    ) {
      issues.push({
        path: `bands.${index}.match.priority_min`,
        message: t('scheduling.bands.priorityRange'),
      });
    }
    if (band.match.bu !== undefined && band.match.bu.trim() === '') {
      issues.push({ path: `bands.${index}.match.bu`, message: t('scheduling.bu.invalidKey') });
    }
  });

  TASK_TYPES.forEach((taskType) => {
    const bandIndex = draft.task_type_defaults[taskType];
    if (
      bandIndex !== undefined &&
      (!Number.isInteger(bandIndex) || bandIndex < 0 || bandIndex >= draft.priority_bands.length)
    ) {
      issues.push({
        path: `task_type_defaults.${taskType}`,
        message: t('scheduling.mappings.invalid', { type: taskType }),
      });
    }
  });

  const buKeys = new Set<string>();
  draft.bu_weights.forEach((row, index) => {
    const bu = row.bu.trim();
    if (!bu || buKeys.has(bu)) {
      issues.push({ path: `bu_weights.${index}.bu`, message: t('scheduling.bu.invalidKey') });
    } else {
      buKeys.add(bu);
    }
    if (!Number.isFinite(row.weight) || row.weight <= 0) {
      issues.push({
        path: `bu_weights.${index}.weight`,
        message: t('scheduling.bu.weightPositive'),
      });
    }
  });

  validateVolume(draft.volume, issues);
  return issues;
}

/** 把校验问题去重成人类可读列表（同一文案只展示一次）。 */
export function uniqueIssueMessages(issues: PolicyIssue[]): string[] {
  return Array.from(new Set(issues.map((issue) => issue.message)));
}