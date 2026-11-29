import { useQuery } from '@tanstack/react-query';
import * as usageApi from '../api/usage';
import { queryKeys } from '../api/queryKeys';
import { shouldRetry } from './queryPolicy';

export interface UsageRangeValue {
  from: string;
  to: string;
}

export function useUsageDaily(range: UsageRangeValue, enabled = true) {
  return useQuery({
    queryKey: queryKeys.usage.daily(range.from, range.to),
    queryFn: () => usageApi.daily(range),
    enabled: enabled && range.from.length > 0 && range.to.length > 0,
    staleTime: 30_000,
    retry: shouldRetry,
  });
}