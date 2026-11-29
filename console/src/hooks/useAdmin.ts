import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as adminApi from '../api/admin';
import { queryKeys } from '../api/queryKeys';
import type { TenantQuota } from '../api/types';
import { shouldRetry } from './queryPolicy';

export function useTenants(page: number, pageSize: number) {
  return useQuery({
    queryKey: queryKeys.admin.tenants(page),
    queryFn: () => adminApi.tenants(page, pageSize),
    placeholderData: keepPreviousData,
    retry: shouldRetry,
  });
}

export function useAudit(page: number, pageSize: number) {
  return useQuery({
    queryKey: queryKeys.admin.audit(page),
    queryFn: () => adminApi.audit(page, pageSize),
    placeholderData: keepPreviousData,
    retry: shouldRetry,
  });
}

export function useUpdateQuota() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { tenantId: string; quota: TenantQuota }) =>
      adminApi.updateQuota(input.tenantId, input.quota),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['admin', 'tenants'] });
    },
  });
}