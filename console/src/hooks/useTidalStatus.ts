import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { queryKeys, type ThroughputWindow } from '../api/queryKeys';
import * as tidalApi from '../api/tidal';
import type { TenantUsageRow, ThroughputPoint, TidalStatus } from '../api/types';
import { POLL_INTERVAL, shouldRetry } from './queryPolicy';

export function useTidalStatus() {
  return useQuery({
    queryKey: queryKeys.tidal.status,
    queryFn: () => tidalApi.status(),
    refetchInterval: POLL_INTERVAL.tidalStatus,
    refetchIntervalInBackground: false,
    staleTime: 5_000,
    retry: shouldRetry,
  });
}

export function useThroughput(window: ThroughputWindow) {
  return useQuery({
    queryKey: queryKeys.tidal.metrics(window),
    queryFn: () => tidalApi.metrics(window),
    refetchInterval: POLL_INTERVAL.throughput,
    refetchIntervalInBackground: false,
    staleTime: 5_000,
    retry: 0,
  });
}

export function useUsageTop(metric: 'cpu_hours' | 'tokens') {
  return useQuery({
    queryKey: queryKeys.tidal.usageTop(metric),
    queryFn: () => tidalApi.usageTop(10),
    staleTime: 30_000,
    retry: false,
  });
}

const FALLBACK_LIMIT = 60;

/** 历史指标端点不可用时，用 10s status 轮询在内存累积最近 60 个点并标注「实时累积视图」。 */
export function useThroughputFallback(status: TidalStatus | undefined): ThroughputPoint[] {
  const [points, setPoints] = useState<ThroughputPoint[]>([]);
  const serverTime = status?.window.server_time;

  useEffect(() => {
    if (!status || !serverTime) return;
    const point: ThroughputPoint = {
      ts: serverTime,
      queued: status.summary.queued,
      running: status.summary.running,
      completed: status.summary.completed_today,
    };
    setPoints((previous) => {
      if (previous.some((item) => item.ts === point.ts)) return previous;
      return [...previous, point].slice(-FALLBACK_LIMIT);
    });
  }, [status, serverTime]);

  return points;
}

export type { TenantUsageRow };