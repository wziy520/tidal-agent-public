import { useQuery } from '@tanstack/react-query';
import { queryKeys } from '../api/queryKeys';
import * as tasksApi from '../api/tasks';
import { TERMINAL_STATES, type TaskState } from '../api/types';
import { POLL_INTERVAL, shouldRetry } from './queryPolicy';

export function useTask(id: string) {
  return useQuery({
    queryKey: queryKeys.tasks.detail(id),
    queryFn: () => tasksApi.get(id),
    enabled: id.length > 0,
    refetchInterval: (query) => {
      const task = query.state.data;
      return task && !TERMINAL_STATES.has(task.state) ? POLL_INTERVAL.taskDetail : false;
    },
    refetchIntervalInBackground: false,
    staleTime: 2_000,
    retry: shouldRetry,
  });
}

export function useTaskEvents(id: string, active: boolean) {
  return useQuery({
    queryKey: queryKeys.tasks.events(id),
    queryFn: () => tasksApi.events(id),
    enabled: id.length > 0,
    refetchInterval: active ? POLL_INTERVAL.taskDetail : false,
    refetchIntervalInBackground: false,
    staleTime: 2_000,
    retry: shouldRetry,
  });
}

export function useTaskLogs(taskId: string, active: boolean, tail = 5000) {
  return useQuery({
    queryKey: queryKeys.tasks.logs(taskId, tail),
    queryFn: () => tasksApi.logs(taskId, tail),
    enabled: taskId.length > 0,
    refetchInterval: active ? POLL_INTERVAL.taskLogs : false,
    refetchIntervalInBackground: false,
    staleTime: 0,
    retry: shouldRetry,
  });
}

export function useTaskArtifacts(taskId: string, enabled = true) {
  return useQuery({
    queryKey: queryKeys.tasks.artifacts(taskId),
    queryFn: () => tasksApi.artifacts(taskId),
    enabled: enabled && taskId.length > 0,
    staleTime: 30_000,
    retry: shouldRetry,
  });
}

export function useQueuePosition(taskId: string, enabled: boolean) {
  return useQuery({
    queryKey: queryKeys.tasks.position(taskId),
    queryFn: () => tasksApi.queuePosition(taskId),
    enabled: enabled && taskId.length > 0,
    refetchInterval: enabled ? POLL_INTERVAL.queuePosition : false,
    refetchIntervalInBackground: false,
    retry: false,
  });
}

export function isTerminalState(state: TaskState | undefined): boolean {
  return state !== undefined && TERMINAL_STATES.has(state);
}