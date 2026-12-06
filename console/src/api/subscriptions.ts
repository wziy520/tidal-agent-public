import { t } from '../i18n';
import { apiGet, apiPatch, apiPost, requestEnvelope } from './client';

/** 周期订阅（14 个周期故事的 CRUD + cron 触发）。 */

export interface Subscription {
  id: string;
  tenant_id: string;
  owner_uid: string;
  workflow_id: string;
  title: string;
  task_type: string;
  cron: string;
  timezone: string;
  params: Record<string, unknown>;
  enabled: boolean;
  next_run_at: string | null;
  last_run_at: string | null;
  last_task_id: string | null;
  last_error: string | null;
  run_count: number;
  failure_count: number;
  created_at: string;
  updated_at: string;
}

export interface SubscriptionPreset {
  story_id: string;
  workflow_id: string;
  title: string;
  task_type: string;
  cron: string;
  timezone: string;
  cadence: string;
  default_params: Record<string, unknown>;
}

export interface SubscriptionCreate {
  workflow_id: string;
  cron?: string | null;
  params?: Record<string, unknown>;
  title?: string | null;
  task_type?: string | null;
  timezone?: string | null;
  enabled?: boolean;
}

export interface SubscriptionUpdate {
  workflow_id?: string;
  cron?: string | null;
  params?: Record<string, unknown>;
  title?: string | null;
  task_type?: string | null;
  timezone?: string | null;
  enabled?: boolean;
}

export async function list(): Promise<Subscription[]> {
  return apiGet<Subscription[]>('/subscriptions');
}

export async function presets(): Promise<SubscriptionPreset[]> {
  return apiGet<SubscriptionPreset[]>('/subscriptions/presets');
}

export async function create(payload: SubscriptionCreate): Promise<Subscription> {
  return apiPost<Subscription>('/subscriptions', payload);
}

export async function update(
  id: string,
  payload: SubscriptionUpdate,
): Promise<Subscription> {
  return apiPatch<Subscription>(`/subscriptions/${encodeURIComponent(id)}`, payload);
}

export async function remove(id: string): Promise<{ id: string; deleted: boolean }> {
  const envelope = await requestEnvelope<{ id: string; deleted: boolean }>(
    `/subscriptions/${encodeURIComponent(id)}`,
    { method: 'DELETE' },
  );
  if (!envelope.data) throw new Error(t('errors.deleteSubscriptionFailed'));
  return envelope.data;
}

export async function trigger(
  id: string,
): Promise<{ subscription_id: string; task_id: string }> {
  return apiPost<{ subscription_id: string; task_id: string }>(
    `/subscriptions/${encodeURIComponent(id)}/trigger`,
    {},
  );
}