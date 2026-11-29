import { apiGet, getPage } from './client';
import type { HeadroomSnapshot, TenantUsageRow, ThroughputPoint, TidalStatus } from './types';
import type { ThroughputWindow } from './queryKeys';

export async function status(): Promise<TidalStatus> {
  return apiGet<TidalStatus>('/tidal/status');
}

export async function headroom(): Promise<HeadroomSnapshot> {
  return apiGet<HeadroomSnapshot>('/tidal/headroom');
}

export async function metrics(window: ThroughputWindow): Promise<ThroughputPoint[]> {
  return apiGet<ThroughputPoint[]>(`/tidal/metrics?window=${window}`);
}

export async function usageTop(limit = 10): Promise<TenantUsageRow[]> {
  return apiGet<TenantUsageRow[]>(`/usage/top?limit=${limit}`);
}

export async function usageDaily(page = 1, limit = 20): Promise<{ items: TenantUsageRow[]; total: number }> {
  const result = await getPage<TenantUsageRow>('/usage/daily', { page, limit });
  return { items: result.items, total: result.meta.total };
}