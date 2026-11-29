import type { TaskType, Template, TemplateParamSchema } from '../../api/types';

/**
 * 5 类任务兜底硬编码子表单（05-console §9.2）。
 * 仅在模板端点不可用或模板未覆盖时使用；字段名与后端处理器约定一致。
 */

function template(
  taskType: TaskType,
  name: string,
  schema: TemplateParamSchema,
  example: Record<string, unknown>,
): Template {
  return {
    id: `fallback-${taskType}`,
    name,
    task_type: taskType,
    version: 'v0-fallback',
    group: 'platform',
    description: '未选择模板时使用的高级参数表单',
    roles: ['技术岗'],
    zero_code: false,
    params_schema: schema,
    default_params: {},
    example_params: example,
    artifacts: [],
    est_duration_s: 1800,
  };
}

const codeDevSchema: TemplateParamSchema = {
  type: 'object',
  required: ['repo_url', 'instruction', 'target_paths'],
  properties: {
    repo_url: { type: 'string', format: 'uri', title: '仓库地址' },
    instruction: { type: 'string', title: '任务说明', 'ui:widget': 'textarea', minLength: 5, maxLength: 4000 },
    target_paths: { type: 'array', title: '目标路径', items: { type: 'string' }, 'ui:options': { maxItems: 20 } },
    branch: { type: 'string', title: '分支' },
    test_command: { type: 'string', title: '测试命令', 'ui:group': 'advanced' },
    base_image: { type: 'string', title: '基础镜像', 'ui:group': 'advanced' },
  },
};

const codeEvalSchema: TemplateParamSchema = {
  type: 'object',
  required: ['suite_id', 'candidate_ref'],
  properties: {
    suite_id: { type: 'string', title: '评测集 ID' },
    candidate_ref: { type: 'string', title: '候选版本' },
    baseline_ref: { type: 'string', title: '基线版本', 'ui:group': 'advanced' },
    metrics: { type: 'array', title: '指标', items: { type: 'string' }, 'ui:options': { maxItems: 8 } },
    timeout_s: { type: 'integer', title: '超时（秒）', minimum: 60, maximum: 7200, multipleOf: 60 },
  },
};

const reviewSchema: TemplateParamSchema = {
  type: 'object',
  required: ['scope_paths', 'ruleset'],
  properties: {
    scope_paths: { type: 'array', title: '审查范围', items: { type: 'string' }, 'ui:options': { maxItems: 100 } },
    ruleset: { type: 'string', title: '规则集', enum: ['default', 'security', 'style'] },
    severity_threshold: { type: 'string', title: '严重度阈值', enum: ['low', 'medium', 'high'] },
    language: { type: 'string', title: '语言', enum: ['auto', 'python', 'typescript'], 'ui:group': 'advanced' },
  },
};

const docSchema: TemplateParamSchema = {
  type: 'object',
  required: ['source_files', 'doc_template'],
  properties: {
    source_files: {
      type: 'array',
      title: '源文件',
      items: { type: 'string' },
      'ui:widget': 'file',
      'ui:options': { accept: ['.pdf', '.docx', '.md'], maxSizeMB: 50, maxItems: 10 },
    },
    doc_template: { type: 'string', title: '文档模板', enum: ['结构化摘要', '周报', '巡检清单'] },
    output_format: { type: 'string', title: '输出格式', enum: ['md', 'docx'] },
    language: { type: 'string', title: '语言', enum: ['zh', 'en'] },
  },
};

const dataSchema: TemplateParamSchema = {
  type: 'object',
  required: ['dataset_ref', 'query_or_sql'],
  properties: {
    dataset_ref: { type: 'string', title: '数据集' },
    query_or_sql: { type: 'string', title: '取数语句', 'ui:widget': 'textarea', minLength: 5 },
    output_format: { type: 'string', title: '输出格式', enum: ['csv', 'xlsx'] },
    row_limit: { type: 'number', title: '行数上限', minimum: 1, maximum: 100000 },
  },
};

export const FALLBACK_TEMPLATES: readonly Template[] = [
  template('code_dev', '代码开发 · 高级参数', codeDevSchema, {
    repo_url: 'https://git.example.com/team/svc',
    instruction: '为支付模块补齐异常分支单测',
    target_paths: ['src/payments'],
  }),
  template('code_eval', '代码评测 · 高级参数', codeEvalSchema, {
    suite_id: 'golden-set-v4',
    candidate_ref: 'refs/heads/feature-x',
  }),
  template('review', '评审 · 高级参数', reviewSchema, {
    scope_paths: ['src/'],
    ruleset: 'security',
  }),
  template('doc', '文档处理 · 高级参数', docSchema, {
    source_files: ['s3://team-docs/specs/prd-2026.docx'],
    doc_template: '结构化摘要',
  }),
  template('data', '数据处理 · 高级参数', dataSchema, {
    dataset_ref: 'warehouse.finance.weekly',
    query_or_sql: 'SELECT week, revenue FROM finance.weekly',
  }),
];

export function fallbackTemplateFor(taskType: TaskType): Template {
  const found = FALLBACK_TEMPLATES.find((item) => item.task_type === taskType);
  if (!found) throw new Error(`未定义 ${taskType} 的兜底模板`);
  return found;
}