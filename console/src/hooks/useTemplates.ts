import { useQuery } from '@tanstack/react-query';
import { queryKeys } from '../api/queryKeys';
import * as templatesApi from '../api/templates';
import type { TaskType } from '../api/types';
import { shouldRetry } from './queryPolicy';

export function useTemplates(taskType?: TaskType) {
  return useQuery({
    queryKey: queryKeys.templates.list(taskType),
    queryFn: () => templatesApi.list(taskType),
    staleTime: 5 * 60_000,
    retry: shouldRetry,
  });
}