import { apiGet, apiPost, getPage, toastUnlessSilent } from './client';
import type { SettlementEvent, SettlementRecord } from './types';

const PAGE_LIMIT = 200;
const MAX_PAGES = 50;

/** 结算（01a §13.3 / D-016）。 */
export type SettlementAction = 'confirm' | 'settle' | 'dispute';

export interface SettlementGenerateRequest {
  period: string;
  tenant_id?: string;
}

export interface SettlementChargebackLine {
  bu: string;
  tenant_count: number;
  cpu_hours: number;
  tokens: number;
  amount: string;
  currency: string;
  settlement_ids: string[];
}

export interface SettlementChargebackResult {
  period: string;
  currency: string;
  total_amount: string;
  lines: SettlementChargebackLine[];
}

/** BU 分摊（chargeback，D-016/D10，platform-admin）。 */
export async function chargeback(period: string): Promise<SettlementChargebackResult> {
  try {
    return await apiPost<SettlementChargebackResult>('/settlements/chargeback', { period });
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function list(period?: string): Promise<SettlementRecord[]> {
  // The list endpoint is paginated (default 50, capped by the server); read
  // all pages so the settlement table never silently truncates.
  const rows: SettlementRecord[] = [];
  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const result = await getPage<SettlementRecord>('/settlements', {
      period,
      page,
      limit: PAGE_LIMIT,
    });
    rows.push(...result.items);
    if (result.items.length < PAGE_LIMIT || rows.length >= result.meta.total) {
      break;
    }
  }
  return rows;
}

/**
 * 省略 tenant_id 时后端为该账期批量生成所有租户，返回数组；
 * 指定 tenant_id 时返回单条记录。
 */
export async function generate(
  payload: SettlementGenerateRequest,
): Promise<SettlementRecord | SettlementRecord[]> {
  try {
    return await apiPost<SettlementRecord | SettlementRecord[]>(
      '/settlements/generate',
      payload,
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function transition(
  id: string,
  action: SettlementAction,
): Promise<SettlementRecord> {
  try {
    return await apiPost<SettlementRecord>(
      `/settlements/${encodeURIComponent(id)}/${action}`,
      {},
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function events(id: string): Promise<SettlementEvent[]> {
  return apiGet<SettlementEvent[]>(`/settlements/${encodeURIComponent(id)}/events`);
}