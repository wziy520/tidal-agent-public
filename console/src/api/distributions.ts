import { apiGet, apiPost, getPage, toastUnlessSilent } from './client';
import type {
  DistributionRecord,
  IsolationAuditEntry,
  IsolationAuditResult,
  Page,
} from './types';

/** 结果分发（01a §13.3）。 */
export async function listByTask(taskId: string): Promise<DistributionRecord[]> {
  return apiGet<DistributionRecord[]>(`/tasks/${encodeURIComponent(taskId)}/distributions`);
}

export async function retry(recordId: string): Promise<DistributionRecord> {
  try {
    return await apiPost<DistributionRecord>(
      `/distributions/${encodeURIComponent(recordId)}/retry`,
      {},
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export type IsolationVerifiedFilter = 'all' | 'true' | 'false';
export type IsolationResultFilter = 'all' | IsolationAuditResult;

export interface IsolationAuditQuery {
  owner_uid?: string;
  result: IsolationResultFilter;
  owner_bind_verified: IsolationVerifiedFilter;
}

/** 分发隔离审计（12 §3，platform-admin / auditor）。 */
export async function isolationAudit(
  query: IsolationAuditQuery,
  page = 1,
  limit = 20,
): Promise<Page<IsolationAuditEntry>> {
  return getPage<IsolationAuditEntry>('/distributions/isolation-audit', {
    owner_uid: query.owner_uid?.trim() || undefined,
    result: query.result === 'all' ? undefined : query.result,
    owner_bind_verified:
      query.owner_bind_verified === 'all' ? undefined : query.owner_bind_verified,
    page,
    limit,
  });
}