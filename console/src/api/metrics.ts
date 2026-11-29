import { apiGet, buildQuery } from './client';
import type {
  AdoptionMetrics,
  MetricsSummary,
  ShowbackMetrics,
  ValueMetrics,
} from './reviewTypes';

/** 采纳率 / 人时 / showback 度量（Spec 15 §3）。 */

function periodQuery(period?: string): string {
  return buildQuery({ period });
}

export async function adoption(period?: string): Promise<AdoptionMetrics> {
  return apiGet<AdoptionMetrics>(`/metrics/adoption${periodQuery(period)}`);
}

export async function value(period?: string): Promise<ValueMetrics> {
  return apiGet<ValueMetrics>(`/metrics/value${periodQuery(period)}`);
}

export async function showback(period?: string): Promise<ShowbackMetrics> {
  return apiGet<ShowbackMetrics>(`/metrics/showback${periodQuery(period)}`);
}

/** 看板聚合：三端点并行合并，任一失败即抛错由页面统一提示。 */
export async function summary(period?: string): Promise<MetricsSummary> {
  const [adoptionMetrics, valueMetrics, showbackMetrics] = await Promise.all([
    adoption(period),
    value(period),
    showback(period),
  ]);
  return { adoption: adoptionMetrics, value: valueMetrics, showback: showbackMetrics };
}