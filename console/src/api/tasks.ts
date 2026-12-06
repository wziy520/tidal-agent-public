import { t } from '../i18n';
import type { TaskFiltersValue } from '../components/tasks/TaskFilters';
import {
  ApiError,
  apiGet,
  apiPost,
  getPage,
  requestEnvelope,
  requestText,
  toastUnlessSilent,
} from './client';
import type {
  Artifact,
  Page,
  QueuePosition,
  Task,
  TaskArtifactsResponse,
  TaskCancelResult,
  TaskCreate,
  TaskEvent,
  TaskLogChunk,
  TaskState,
  TaskType,
} from './types';

export interface TaskListQuery extends TaskFiltersValue {
  page: number;
  limit: number;
}

export async function list(query: TaskListQuery): Promise<Page<Task>> {
  return getPage<Task>('/tasks', {
    state: query.state,
    task_type: query.task_type,
    q: query.q,
    page: query.page,
    limit: query.limit,
  });
}

export async function get(id: string): Promise<Task> {
  return apiGet<Task>(`/tasks/${encodeURIComponent(id)}`);
}

export async function create(payload: TaskCreate, idempotencyKey?: string): Promise<Task> {
  const headers: Record<string, string> = {};
  // 01a §9：幂等键只通过 header 传递，请求体不得出现 idempotency_key。
  if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
  try {
    return await apiPost<Task>('/tasks', payload, headers);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function cancel(id: string, reason?: string): Promise<TaskCancelResult> {
  try {
    return await apiPost<TaskCancelResult>(`/tasks/${encodeURIComponent(id)}/cancel`, {
      reason: reason ?? '',
    });
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

/** 时间线端点缺失时降级为空事件（仅展示当前状态，不伪造历史）。 */
export async function events(id: string): Promise<TaskEvent[]> {
  try {
    return await apiGet<TaskEvent[]>(`/tasks/${encodeURIComponent(id)}/events`);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return [];
    throw error;
  }
}

export async function logs(id: string, tail = 5000): Promise<TaskLogChunk> {
  try {
    return await apiGet<TaskLogChunk>(`/tasks/${encodeURIComponent(id)}/logs?tail=${tail}`);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      return { lines: [], truncated: false, cursor: '' };
    }
    throw error;
  }
}

export async function artifacts(id: string): Promise<TaskArtifactsResponse> {
  return apiGet<TaskArtifactsResponse>(`/tasks/${encodeURIComponent(id)}/artifacts`);
}

export async function queuePosition(id: string): Promise<QueuePosition> {
  return apiGet<QueuePosition>(`/queue/position/${encodeURIComponent(id)}`);
}

export async function requestArtifactUrl(id: string, artifact: Artifact): Promise<string> {
  const envelope = await requestEnvelope<{ url: string }>(
    `/tasks/${encodeURIComponent(id)}/artifacts/sign?path=${encodeURIComponent(artifact.path)}`,
  );
  if (!envelope.data?.url) throw new Error(t('errors.signedUrlEmpty'));
  return envelope.data.url;
}

export async function uploadFile(file: File): Promise<string> {
  const form = new FormData();
  form.append('file', file);
  const envelope = await requestEnvelope<{ uri: string }>('/uploads', {
    method: 'POST',
    body: form,
  });
  if (!envelope.data?.uri) throw new Error(t('errors.uploadNoUri'));
  return envelope.data.uri;
}

/** 日志下载返回 text/plain（非 JSON 信封），因此走原生 fetch。 */
export async function downloadText(id: string): Promise<string> {
  return requestText(`/tasks/${encodeURIComponent(id)}/logs/download`);
}

export type { TaskState, TaskType };