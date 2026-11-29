import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as settlementsApi from '../api/settlements';
import type { SettlementAction, SettlementGenerateRequest } from '../api/settlements';
import { queryKeys } from '../api/queryKeys';
import { shouldRetry } from './queryPolicy';

export function useSettlements(period?: string) {
  return useQuery({
    queryKey: queryKeys.settlements.list(period),
    queryFn: () => settlementsApi.list(period),
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

export function useSettlementEvents(settlementId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.settlements.events(settlementId),
    queryFn: () => settlementsApi.events(settlementId),
    enabled: enabled && settlementId.length > 0,
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

export function useGenerateSettlement() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: SettlementGenerateRequest) => settlementsApi.generate(payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.settlements.all });
    },
  });
}

export function useGenerateChargeback() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (period: string) => settlementsApi.chargeback(period),
    onSuccess: () => {
      // Chargeback also materialises any missing period settlements.
      void queryClient.invalidateQueries({ queryKey: queryKeys.settlements.all });
    },
  });
}

export function useSettlementTransition() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; action: SettlementAction }) =>
      settlementsApi.transition(input.id, input.action),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.settlements.all });
    },
  });
}