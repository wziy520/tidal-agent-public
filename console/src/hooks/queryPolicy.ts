import { ApiError } from '../api/client';

/** GET 对 5xx/网络错误最多重试 2 次；4xx 一律不重试（05-console §6.1）。 */
export function shouldRetry(failureCount: number, error: unknown): boolean {
  if (error instanceof ApiError && error.status >= 400 && error.status < 500) return false;
  return failureCount < 2;
}

export const POLL_INTERVAL = {
  taskDetail: 5_000,
  queuePosition: 10_000,
  taskLogs: 3_000,
  tidalStatus: 10_000,
  taskList: 15_000,
  throughput: 10_000,
  schedulingLive: 5_000,
} as const;