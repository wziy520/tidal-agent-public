import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as distributionsApi from '../api/distributions';
import { queryKeys } from '../api/queryKeys';
import { shouldRetry } from './queryPolicy';

export function useDistributions(taskId: string) {
  return useQuery({
    queryKey: queryKeys.distributions.byTask(taskId),
    queryFn: () => distributionsApi.listByTask(taskId),
    enabled: taskId.length > 0,
    staleTime: 5_000,
    retry: shouldRetry,
  });
}

export function useRetryDistribution(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (recordId: string) => distributionsApi.retry(recordId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.distributions.byTask(taskId) });
    },
  });
}