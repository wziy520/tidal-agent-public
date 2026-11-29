import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as mcpApi from '../api/mcp';
import { queryKeys } from '../api/queryKeys';
import type { UserConnectorConfigCreate, UserConnectorConfigUpdate } from '../api/types';
import { shouldRetry } from './queryPolicy';

export function useMcpCatalog() {
  return useQuery({
    queryKey: queryKeys.mcp.catalog,
    queryFn: mcpApi.getCatalog,
    staleTime: 60_000,
    retry: shouldRetry,
  });
}

export function useMyConnectors() {
  return useQuery({
    queryKey: queryKeys.mcp.myConnectors,
    queryFn: mcpApi.listMyConnectors,
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

export function useCreateMyConnector() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (payload: UserConnectorConfigCreate) => mcpApi.createMyConnector(payload),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.mcp.myConnectors });
    },
  });
}

export function useUpdateMyConnector() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, payload }: { id: string; payload: UserConnectorConfigUpdate }) =>
      mcpApi.updateMyConnector(id, payload),
    onSuccess: (next) => {
      queryClient.setQueryData(
        queryKeys.mcp.myConnectors,
        (current: Awaited<ReturnType<typeof mcpApi.listMyConnectors>> | undefined) =>
          current?.map((config) => (config.id === next.id ? next : config)),
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.mcp.myConnectors });
    },
  });
}

export function useDeleteMyConnector() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => mcpApi.deleteMyConnector(id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.mcp.myConnectors });
    },
  });
}

export function useConnectorTools(configId: string | null) {
  return useQuery({
    queryKey: queryKeys.mcp.tools(configId ?? 'none'),
    queryFn: () => mcpApi.discoverTools(configId as string),
    enabled: configId !== null,
    staleTime: 30_000,
    retry: shouldRetry,
  });
}