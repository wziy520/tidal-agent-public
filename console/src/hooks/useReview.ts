import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as reviewApi from '../api/review';
import type { AdoptWithEditsPayload, RejectPayload } from '../api/review';
import { queryKeys } from '../api/queryKeys';
import type { ReviewAction, ReviewListQuery, ReviewSort } from '../api/reviewTypes';
import { shouldRetry } from './queryPolicy';

export function useReviewQueue(query: ReviewListQuery, sort: ReviewSort) {
  return useQuery({
    queryKey: queryKeys.review.queue(query, sort),
    queryFn: () => reviewApi.queue(query),
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

/** 审核详情（diff/步骤/产物/风险依据），仅供详情抽屉按需加载。 */
export function useReviewDetail(taskId: string | null) {
  return useQuery({
    queryKey: queryKeys.review.detail(taskId ?? ''),
    queryFn: () => reviewApi.detail(taskId as string),
    enabled: taskId !== null,
    staleTime: 10_000,
    retry: shouldRetry,
  });
}

/** 审核动作统一失效：队列 + 度量（采纳/驳回影响采纳率与人时）。 */
function useReviewMutation<TInput, TResult>(
  mutationFn: (input: TInput) => Promise<TResult>,
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.review.all });
      void queryClient.invalidateQueries({ queryKey: queryKeys.metrics.all });
    },
  });
}

export function useAdoptReview() {
  return useReviewMutation<string, ReviewAction>((taskId) => reviewApi.adopt(taskId));
}

export function useRejectReview() {
  return useReviewMutation<{ taskId: string; payload: RejectPayload }, ReviewAction>(
    ({ taskId, payload }) => reviewApi.reject(taskId, payload),
  );
}

export function useAdoptWithEdits() {
  return useReviewMutation<{ taskId: string; payload: AdoptWithEditsPayload }, ReviewAction>(
    ({ taskId, payload }) => reviewApi.adoptWithEdits(taskId, payload),
  );
}