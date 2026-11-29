import { apiGet, apiPost, getPage, toastUnlessSilent } from './client';
import type {
  ReviewAction,
  ReviewDetail,
  ReviewItem,
  ReviewListQuery,
} from './reviewTypes';
import type { Page } from './types';

/** 自主审核工作台（Spec 15 §1，owner-scoped，employee+）。 */

export async function queue(query: ReviewListQuery = {}): Promise<Page<ReviewItem>> {
  return getPage<ReviewItem>('/review/queue', {
    state: query.state ?? 'pending',
    risk: query.risk,
    page: query.page ?? 1,
    limit: query.limit ?? 50,
  });
}

export async function detail(taskId: string): Promise<ReviewDetail> {
  return apiGet<ReviewDetail>(`/review/${encodeURIComponent(taskId)}`);
}

export async function adopt(taskId: string): Promise<ReviewAction> {
  try {
    return await apiPost<ReviewAction>(`/review/${encodeURIComponent(taskId)}/adopt`, {});
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export interface RejectPayload {
  feedback: string;
  rerun: boolean;
}

export async function reject(taskId: string, payload: RejectPayload): Promise<ReviewAction> {
  try {
    return await apiPost<ReviewAction>(
      `/review/${encodeURIComponent(taskId)}/reject`,
      payload,
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export interface AdoptWithEditsPayload {
  edited_artifact: string;
}

export async function adoptWithEdits(
  taskId: string,
  payload: AdoptWithEditsPayload,
): Promise<ReviewAction> {
  try {
    return await apiPost<ReviewAction>(
      `/review/${encodeURIComponent(taskId)}/adopt-with-edits`,
      payload,
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}