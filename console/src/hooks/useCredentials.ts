import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as credentialsApi from '../api/credentials';
import { queryKeys } from '../api/queryKeys';
import type { CredentialCreate } from '../api/types';
import { shouldRetry } from './queryPolicy';

export function useCredentials() {
  return useQuery({
    queryKey: queryKeys.credentials.list(),
    queryFn: credentialsApi.list,
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

export function useRegisterCredential() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: CredentialCreate) => credentialsApi.register(payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.credentials.all });
    },
  });
}

export function useRevokeCredential() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => credentialsApi.revoke(id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.credentials.all });
    },
  });
}