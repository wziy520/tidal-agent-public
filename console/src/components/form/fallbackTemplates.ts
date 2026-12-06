import type { TaskType, Template, TemplateParamSchema } from '../../api/types';
import { localizedMeta } from '../../i18n';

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
  return localizedMeta({
    id: `fallback-${taskType}`,
    name,
    task_type: taskType,
    version: 'v0-fallback',
    group: 'platform',
    description: 'fallback.description',
    roles: ['技术岗'],
    zero_code: false,
    params_schema: { ...schema, properties: localizedMeta(schema.properties ?? {}) },
    default_params: {},
    example_params: example,
    artifacts: [],
    est_duration_s: 1800,
  });
}

const codeDevSchema: TemplateParamSchema = {
  type: 'object',
  required: ['repo_url', 'instruction', 'target_paths'],
  properties: {
    repo_url: { type: 'string', format: 'uri', title: 'fallback.field.repoUrl' },
    instruction: {
      type: 'string',
      title: 'fallback.field.instruction',
      'ui:widget': 'textarea',
      minLength: 5,
      maxLength: 4000,
    },
    target_paths: {
      type: 'array',
      title: 'fallback.field.targetPaths',
      items: { type: 'string' },
      'ui:options': { maxItems: 20 },
    },
    branch: { type: 'string', title: 'fallback.field.branch' },
    test_command: { type: 'string', title: 'fallback.field.testCommand', 'ui:group': 'advanced' },
    base_image: { type: 'string', title: 'fallback.field.baseImage', 'ui:group': 'advanced' },
  },
};

const codeEvalSchema: TemplateParamSchema = {
  type: 'object',
  required: ['suite_id', 'candidate_ref'],
  properties: {
    suite_id: { type: 'string', title: 'fallback.field.suiteId' },
    candidate_ref: { type: 'string', title: 'fallback.field.candidateRef' },
    baseline_ref: { type: 'string', title: 'fallback.field.baselineRef', 'ui:group': 'advanced' },
    metrics: {
      type: 'array',
      title: 'fallback.field.metrics',
      items: { type: 'string' },
      'ui:options': { maxItems: 8 },
    },
    timeout_s: {
      type: 'integer',
      title: 'fallback.field.timeout',
      minimum: 60,
      maximum: 7200,
      multipleOf: 60,
    },
  },
};

const reviewSchema: TemplateParamSchema = {
  type: 'object',
  required: ['scope_paths', 'ruleset'],
  properties: {
    scope_paths: {
      type: 'array',
      title: 'fallback.field.scopePaths',
      items: { type: 'string' },
      'ui:options': { maxItems: 100 },
    },
    ruleset: {
      type: 'string',
      title: 'fallback.field.ruleset',
      enum: ['default', 'security', 'style'],
    },
    severity_threshold: {
      type: 'string',
      title: 'fallback.field.severity',
      enum: ['low', 'medium', 'high'],
    },
    language: {
      type: 'string',
      title: 'fallback.field.language',
      enum: ['auto', 'python', 'typescript'],
      'ui:group': 'advanced',
    },
  },
};

const docSchema: TemplateParamSchema = {
  type: 'object',
  required: ['source_files', 'doc_template'],
  properties: {
    source_files: {
      type: 'array',
      title: 'fallback.field.sourceFiles',
      items: { type: 'string' },
      'ui:widget': 'file',
      'ui:options': { accept: ['.pdf', '.docx', '.md'], maxSizeMB: 50, maxItems: 10 },
    },
    doc_template: {
      type: 'string',
      title: 'fallback.field.docTemplate',
      enum: ['结构化摘要', '周报', '巡检清单'],
    },
    output_format: { type: 'string', title: 'fallback.field.outputFormat', enum: ['md', 'docx'] },
    language: { type: 'string', title: 'fallback.field.language', enum: ['zh', 'en'] },
  },
};

const dataSchema: TemplateParamSchema = {
  type: 'object',
  required: ['dataset_ref', 'query_or_sql'],
  properties: {
    dataset_ref: { type: 'string', title: 'fallback.field.dataset' },
    query_or_sql: {
      type: 'string',
      title: 'fallback.field.query',
      'ui:widget': 'textarea',
      minLength: 5,
    },
    output_format: { type: 'string', title: 'fallback.field.outputFormat', enum: ['csv', 'xlsx'] },
    row_limit: { type: 'number', title: 'fallback.field.rowLimit', minimum: 1, maximum: 100000 },
  },
};

export const FALLBACK_TEMPLATES: readonly Template[] = [
  template('code_dev', 'fallback.name.code_dev', codeDevSchema, {
    repo_url: 'https://git.example.com/team/svc',
    instruction: 'Add unit tests for the payment module error branches',
    target_paths: ['src/payments'],
  }),
  template('code_eval', 'fallback.name.code_eval', codeEvalSchema, {
    suite_id: 'golden-set-v4',
    candidate_ref: 'refs/heads/feature-x',
  }),
  template('review', 'fallback.name.review', reviewSchema, {
    scope_paths: ['src/'],
    ruleset: 'security',
  }),
  template('doc', 'fallback.name.doc', docSchema, {
    source_files: ['s3://team-docs/specs/prd-2026.docx'],
    doc_template: '结构化摘要',
  }),
  template('data', 'fallback.name.data', dataSchema, {
    dataset_ref: 'warehouse.finance.weekly',
    query_or_sql: 'SELECT week, revenue FROM finance.weekly',
  }),
];

export function fallbackTemplateFor(taskType: TaskType): Template {
  const found = FALLBACK_TEMPLATES.find((item) => item.task_type === taskType);
  if (!found) throw new Error(`No fallback template defined for ${taskType}`);
  return found;
}
