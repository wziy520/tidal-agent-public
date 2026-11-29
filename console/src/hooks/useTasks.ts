import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as tasksApi from '../api/tasks';
import { queryKeys } from '../api/queryKeys';
import { TERMINAL_STATES, type TaskState } from '../api/types';
import type { TaskFiltersValue } from '../components/tasks/TaskFilters';
import { POLL_INTERVAL, shouldRetry } from './queryPolicy';

export interface UseTasksParams extends TaskFiltersValue {
  page: number;
  pageSize: number;
}

export function useTasks(params: UseTasksParams) {
  return useQuery({
    queryKey: queryKeys.tasks.list(params),
    queryFn: () =>
      tasksApi.list({
        state: params.state,
        task_type: params.task_type,
        q: params.q,
        page: params.page,
        limit: params.pageSize,
      }),
    placeholderData: keepPreviousData,
    refetchInterval: params.page === 1 ? POLL_INTERVAL.taskList : false,
    refetchIntervalInBackground: false,
    staleTime: 5_000,
    retry: shouldRetry,
  });
}

export function useCancelTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (taskId: string) => tasksApi.cancel(taskId),
    onSuccess: (_task, taskId) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.tasks.all });
      void queryClient.invalidateQueries({ queryKey: queryKeys.tasks.detail(taskId) });
    },
  });
}

export function isTaskActive(state: TaskState | undefined): boolean {
  return state !== undefined && !TERMINAL_STATES.has(state);
}