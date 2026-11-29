import { getPage } from './client';
import type { UsageDailyRow } from './types';

export interface UsageRange {
  from: string;
  to: string;
  tenantId?: string;
}

const DAILY_PAGE_LIMIT = 1000;
const MAX_PAGES = 100;

/**
 * 日粒度用量与 showback（tokens_in/out、CPU·h、任务数、金额）。
 * 后端分页（默认 200、上限 1000），这里自动翻页以消费完整 meta.total。
 */
export async function daily(range: UsageRange): Promise<UsageDailyRow[]> {
  const rows: UsageDailyRow[] = [];
  for (let page = 1; page <= MAX_PAGES; page += 1) {
    const result = await getPage<UsageDailyRow>('/usage/daily', {
      from: range.from,
      to: range.to,
      tenant_id: range.tenantId,
      page,
      limit: DAILY_PAGE_LIMIT,
    });
    rows.push(...result.items);
    if (rows.length >= result.meta.total || result.items.length < DAILY_PAGE_LIMIT) {
      break;
    }
  }
  return rows;
}