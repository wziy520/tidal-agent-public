import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as patsApi from '../api/pats';
import { queryKeys } from '../api/queryKeys';
import type { PersonalAccessTokenCreate } from '../api/types';
import { shouldRetry } from './queryPolicy';

export function usePats() {
  return useQuery({
    queryKey: queryKeys.pats.list,
    queryFn: patsApi.list,
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

export function useCreatePat() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: PersonalAccessTokenCreate) => patsApi.create(payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.pats.all });
    },
  });
}

export function useRevokePat() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => patsApi.revoke(id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.pats.all });
    },
  });
}