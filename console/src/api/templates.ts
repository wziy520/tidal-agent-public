import { getPage } from './client';
import type { TaskType, Template, TemplateParamSchema, TemplateRecord } from './types';

const PAGE_LIMIT = 200;
const MAX_PAGES = 50;

/** 后端 TemplateRecord（权威 DTO）→ 控制台展示模型。 */
export function toTemplate(record: TemplateRecord): Template {
  const schema = record.params_schema as Partial<TemplateParamSchema> | undefined;
  return {
    id: record.id,
    name: record.display_name || record.name,
    task_type: record.task_type,
    version: `v${record.version}`,
    group: record.scope,
    description: record.description ?? '',
    roles: record.roles ?? [],
    zero_code: record.zero_code ?? false,
    params_schema: {
      type: 'object',
      required: schema?.required ?? [],
      properties: schema?.properties ?? {},
    },
    default_params: record.defaults ?? {},
    example_params: record.example_params ?? {},
    artifacts: record.artifacts ?? [],
    est_duration_s: record.est_duration_s,
    sensitivity: record.sensitivity,
  };
}

export async function list(taskType?: TaskType): Promise<Template[]> {
  try {
    // The backend paginates (default 20); read every page so a tenant with
    // many templates does not silently lose choices in the wizard.
    const records: TemplateRecord[] = [];
    for (let page = 1; page <= MAX_PAGES; page += 1) {
      const result = await getPage<TemplateRecord>('/templates', {
        task_type: taskType,
        page,
        limit: PAGE_LIMIT,
      });
      records.push(...result.items);
      if (
        result.items.length < PAGE_LIMIT ||
        records.length >= result.meta.total
      ) {
        break;
      }
    }
    return records.map(toTemplate);
  } catch {
    // 模板端点不可达时返回空列表，表单自动降级到 5 类硬编码子表单
    return [];
  }
}