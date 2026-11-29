import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as feedbackApi from '../api/feedback';
import { queryKeys } from '../api/queryKeys';
import type { FeedbackCreate } from '../api/reviewTypes';
import { shouldRetry } from './queryPolicy';

export function useTaskFeedback(taskId: string, enabled = false) {
  return useQuery({
    queryKey: queryKeys.feedback.byTask(taskId),
    queryFn: () => feedbackApi.get(taskId),
    enabled: enabled && taskId.length > 0,
    staleTime: 30_000,
    retry: shouldRetry,
  });
}

export function useSubmitFeedback() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { taskId: string; payload: FeedbackCreate }) =>
      feedbackApi.submit(input.taskId, input.payload),
    onSuccess: (record) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.feedback.all });
      void queryClient.invalidateQueries({ queryKey: queryKeys.metrics.all });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.feedback.byTask(record.task_id),
      });
    },
  });
}