import { useQuery } from '@tanstack/react-query';
import * as metricsApi from '../api/metrics';
import { queryKeys } from '../api/queryKeys';
import { shouldRetry } from './queryPolicy';

export function useAdoptionMetrics(period?: string) {
  return useQuery({
    queryKey: queryKeys.metrics.adoption(period),
    queryFn: () => metricsApi.adoption(period),
    staleTime: 30_000,
    retry: shouldRetry,
  });
}

export function useValueMetrics(period?: string) {
  return useQuery({
    queryKey: queryKeys.metrics.value(period),
    queryFn: () => metricsApi.value(period),
    staleTime: 30_000,
    retry: shouldRetry,
  });
}

export function useShowbackMetrics(period?: string) {
  return useQuery({
    queryKey: queryKeys.metrics.showback(period),
    queryFn: () => metricsApi.showback(period),
    staleTime: 30_000,
    retry: shouldRetry,
  });
}

/** showback 看板一次拉取三端点并合并（adoption + value + showback）。 */
export function useMetricsSummary(period?: string) {
  return useQuery({
    queryKey: queryKeys.metrics.summary(period),
    queryFn: () => metricsApi.summary(period),
    staleTime: 30_000,
    retry: shouldRetry,
  });
}