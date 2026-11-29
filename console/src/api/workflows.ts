import { apiGet, getPage } from './client';
import type { WorkflowCatalogEntry } from './types';

const PAGE_LIMIT = 200;
const MAX_PAGES = 5;

/**
 * 浏览 135 个可执行工作流定义（Spec 13 §7）。
 * 工作流目录不可达时返回空列表，向导仍可使用模板路径。
 */
export async function list(): Promise<WorkflowCatalogEntry[]> {
  try {
    const entries: WorkflowCatalogEntry[] = [];
    for (let page = 1; page <= MAX_PAGES; page += 1) {
      const result = await getPage<WorkflowCatalogEntry>('/workflows', {
        page,
        limit: PAGE_LIMIT,
      });
      entries.push(...result.items);
      if (result.items.length < PAGE_LIMIT || entries.length >= result.meta.total) {
        break;
      }
    }
    return entries;
  } catch {
    return [];
  }
}

export async function get(id: string): Promise<WorkflowCatalogEntry | null> {
  try {
    return await apiGet<WorkflowCatalogEntry>(
      `/workflows/${encodeURIComponent(id)}`,
    );
  } catch {
    return null;
  }
}