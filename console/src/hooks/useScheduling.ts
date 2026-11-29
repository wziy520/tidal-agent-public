import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as distributionsApi from '../api/distributions';
import type { IsolationAuditQuery } from '../api/distributions';
import { queryKeys } from '../api/queryKeys';
import * as schedulingApi from '../api/scheduling';
import type { SchedulingPauseState, SchedulingPolicy } from '../api/types';
import { POLL_INTERVAL, shouldRetry } from './queryPolicy';

/** 暂停状态返回后立即同步 policy 缓存，避免等待轮询/重取造成 UI 滞后。 */
function applyPauseState(
  queryClient: ReturnType<typeof useQueryClient>,
  state: SchedulingPauseState,
): void {
  queryClient.setQueryData<SchedulingPolicy>(queryKeys.scheduling.policy, (current) =>
    current
      ? {
          ...current,
          volume: {
            ...current.volume,
            global_paused: state.global_paused,
            paused_tenants: [...state.paused_tenants],
          },
        }
      : current,
  );
}

export function useSchedulingPolicy() {
  return useQuery({
    queryKey: queryKeys.scheduling.policy,
    queryFn: () => schedulingApi.getPolicy(),
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

/** 实时量级 5s 轮询（12 §2 GET /scheduling/live）。 */
export function useLiveVolume() {
  return useQuery({
    queryKey: queryKeys.scheduling.live,
    queryFn: () => schedulingApi.live(),
    refetchInterval: POLL_INTERVAL.schedulingLive,
    refetchIntervalInBackground: false,
    staleTime: 4_000,
    retry: shouldRetry,
  });
}

export function useSaveSchedulingPolicy() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (policy: Parameters<typeof schedulingApi.updatePolicy>[0]) =>
      schedulingApi.updatePolicy(policy),
    onSuccess: (saved) => {
      queryClient.setQueryData(queryKeys.scheduling.policy, saved);
      void queryClient.invalidateQueries({ queryKey: queryKeys.scheduling.all });
    },
  });
}

export function usePauseScheduling() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (scope: Parameters<typeof schedulingApi.pause>[0]) =>
      schedulingApi.pause(scope),
    onSuccess: (state) => {
      applyPauseState(queryClient, state);
      void queryClient.invalidateQueries({ queryKey: queryKeys.scheduling.all });
    },
  });
}

export function useResumeScheduling() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (scope: Parameters<typeof schedulingApi.resume>[0]) =>
      schedulingApi.resume(scope),
    onSuccess: (state) => {
      applyPauseState(queryClient, state);
      void queryClient.invalidateQueries({ queryKey: queryKeys.scheduling.all });
    },
  });
}

export function useIsolationAudit(
  filters: IsolationAuditQuery,
  page: number,
  pageSize: number,
) {
  return useQuery({
    queryKey: queryKeys.distributions.isolationAudit({ ...filters, page, pageSize }),
    queryFn: () => distributionsApi.isolationAudit(filters, page, pageSize),
    placeholderData: keepPreviousData,
    staleTime: 10_000,
    retry: shouldRetry,
  });
}