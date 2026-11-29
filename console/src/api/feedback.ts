import { apiGet, apiPost, toastUnlessSilent } from './client';
import type { FeedbackCreate, FeedbackRecord } from './reviewTypes';

/** 用户度量反馈（Spec 15 §2，采纳后主动提交，可跳过）。 */

export async function submit(
  taskId: string,
  payload: FeedbackCreate,
): Promise<FeedbackRecord> {
  try {
    return await apiPost<FeedbackRecord>(
      `/tasks/${encodeURIComponent(taskId)}/feedback`,
      payload,
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function get(taskId: string): Promise<FeedbackRecord> {
  return apiGet<FeedbackRecord>(`/tasks/${encodeURIComponent(taskId)}/feedback`);
}