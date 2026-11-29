import type {
  AuditEntry,
  HeadroomSnapshot,
  QuotaSnapshot,
  QueueSummary,
  UsageDailyRow,
  Task,
  TaskEvent,
  TaskState,
  Tenant,
  TenantUsageRow,
  ThroughputPoint,
  Template,
  WindowState,
  WorkflowCatalogEntry,
} from '../api/types';

/** 兼容既有导入：§13 工作流 fixtures 独立维护在 workflowFixtures.ts。 */
export {
  createCredentials,
  createDistributionRecords,
  createNotificationPreferences,
  createSettlementEvents,
  createSettlements,
  currentSettlementPeriod,
} from './workflowFixtures';

const MINUTE = 60_000;

function iso(offsetMs: number): string {
  return new Date(Date.now() + offsetMs).toISOString();
}

function minutesAgo(minutes: number): string {
  return iso(-minutes * MINUTE);
}

interface TaskSeed {
  id: string;
  title: string;
  task_type: Task['task_type'];
  state: TaskState;
  priority?: number;
  attempts?: number;
  createdMinutesAgo?: number;
  deadline?: string | null;
  result_uri?: string | null;
  error?: string | null;
  params?: Record<string, unknown>;
  checkpoint?: { uri: string; step: number } | null;
}

function makeTask(seed: TaskSeed): Task {
  const created = minutesAgo(seed.createdMinutesAgo ?? 60);
  const terminal = ['SUCCEEDED', 'FAILED', 'CANCELLED', 'EXPIRED'].includes(seed.state);
  const running = ['RUNNING', 'CHECKPOINTED', 'PREEMPTED'].includes(seed.state);
  return {
    id: seed.id,
    tenant_id: 't-employee',
    owner_uid: 'u-employee',
    task_type: seed.task_type,
    title: seed.title,
    params: seed.params ?? {},
    priority: seed.priority ?? 50,
    deadline: seed.deadline ?? iso(24 * 60 * MINUTE),
    idempotency_key: null,
    state: seed.state,
    attempts: seed.attempts ?? 0,
    max_attempts: 3,
    checkpoint_uri: seed.checkpoint?.uri ?? null,
    checkpoint_step: seed.checkpoint?.step ?? 0,
    result_uri: seed.result_uri ?? null,
    error: seed.error ?? null,
    est_cpu: 2,
    est_mem_gb: 4,
    est_duration_s: 1800,
    tokens_used: seed.state === 'SUCCEEDED' ? 128_400 : running ? 42_000 : 0,
    cpu_seconds: seed.state === 'SUCCEEDED' ? 3_260.5 : running ? 980.2 : 0,
    created_at: created,
    updated_at: minutesAgo(Math.max(0, (seed.createdMinutesAgo ?? 60) - 30)),
    queued_at: seed.state === 'DRAFT' ? null : created,
    started_at: running || terminal ? minutesAgo(Math.max(0, (seed.createdMinutesAgo ?? 60) - 2)) : null,
    finished_at: terminal ? minutesAgo(5) : null,
  };
}

function event(
  taskId: string,
  from: TaskState,
  to: TaskState,
  minutes: number,
  actor = 'system:scheduler',
  reason = '',
): TaskEvent {
  return { task_id: taskId, from_state: from, to_state: to, ts: minutesAgo(minutes), actor, reason };
}

export function createTasks(): Task[] {
  const base: Task[] = [
    makeTask({
      id: 'task-loop',
      title: '夜间批量补全单元测试（演示抢占恢复）',
      task_type: 'code_dev',
      state: 'RUNNING',
      priority: 80,
      attempts: 2,
      createdMinutesAgo: 240,
      checkpoint: { uri: 's3://tidal-artifacts/t-employee/task-loop/ckpt-3.json', step: 3 },
      params: {
        repo_url: 'https://git.example.com/team/payments',
        instruction: '为支付回调链路补齐边界条件单测',
        target_paths: ['src/payments'],
        branch: 'main',
      },
    }),
    makeTask({
      id: 'task-queued',
      title: '经营周报自动汇总',
      task_type: 'data',
      state: 'QUEUED',
      priority: 80,
      createdMinutesAgo: 42,
      params: {
        dataset_ref: 'warehouse.finance.weekly',
        query_or_sql: 'SELECT week, revenue FROM finance.weekly',
        output_format: 'xlsx',
      },
    }),
    makeTask({
      id: 'task-running',
      title: '接口文档一致性巡检',
      task_type: 'doc',
      state: 'RUNNING',
      createdMinutesAgo: 90,
    }),
    makeTask({
      id: 'task-succeeded',
      title: '产品需求文档结构化',
      task_type: 'doc',
      state: 'SUCCEEDED',
      createdMinutesAgo: 600,
      result_uri: 's3://tidal-artifacts/t-employee/task-succeeded/manifest.json',
    }),
    makeTask({
      id: 'task-failed',
      title: '评测基线回归（失败演示）',
      task_type: 'code_eval',
      state: 'FAILED',
      createdMinutesAgo: 700,
      error: '评测超时：suite golden-set 在 7200s 内未完成',
    }),
    makeTask({ id: 'task-cancelled', title: '临时文档清洗', task_type: 'doc', state: 'CANCELLED', createdMinutesAgo: 800 }),
    makeTask({ id: 'task-expired', title: '季度合同比对', task_type: 'doc', state: 'EXPIRED', createdMinutesAgo: 900 }),
    makeTask({ id: 'task-draft', title: '草稿：设计稿走查', task_type: 'review', state: 'DRAFT', createdMinutesAgo: 12 }),
    makeTask({ id: 'task-admitted', title: '批量表文档补全', task_type: 'data', state: 'ADMITTED', createdMinutesAgo: 55 }),
    makeTask({
      id: 'task-checkpointed',
      title: '移动端依赖升级检查',
      task_type: 'code_dev',
      state: 'CHECKPOINTED',
      createdMinutesAgo: 300,
      checkpoint: { uri: 's3://tidal-artifacts/t-employee/task-checkpointed/ckpt-7.json', step: 7 },
    }),
    makeTask({ id: 'task-preempted', title: '告警根因聚类', task_type: 'data', state: 'PREEMPTED', createdMinutesAgo: 320 }),
  ];

  const generated: Task[] = Array.from({ length: 14 }, (_, index) => {
    const states: TaskState[] = ['QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED'];
    const types: Task['task_type'][] = ['code_dev', 'code_eval', 'review', 'doc', 'data'];
    const number = String(index + 1).padStart(2, '0');
    return makeTask({
      id: `task-gen-${number}`,
      title: `批量任务样例 ${number}`,
      task_type: types[index % types.length],
      state: states[index % states.length],
      createdMinutesAgo: 1_000 + index * 17,
    });
  });

  return [...base, ...generated];
}

export function createTaskEvents(): TaskEvent[] {
  return [
    event('task-loop', 'DRAFT', 'QUEUED', 240, 'u-employee', '提交任务'),
    event('task-loop', 'QUEUED', 'ADMITTED', 238),
    event('task-loop', 'ADMITTED', 'RUNNING', 237, 'system:scheduler', '首个窗口准入'),
    event('task-loop', 'RUNNING', 'CHECKPOINTED', 200, 'system:runner', '步骤检查点已保存'),
    event('task-loop', 'CHECKPOINTED', 'PREEMPTED', 198, 'system:watchdog', '推理 SLO 红线，紧急抢占'),
    event('task-loop', 'PREEMPTED', 'QUEUED', 190, 'system:scheduler', '重新排队等待下一窗口'),
    event('task-loop', 'QUEUED', 'ADMITTED', 120),
    event('task-loop', 'ADMITTED', 'RUNNING', 118, 'system:runner', '从检查点恢复'),
    event('task-running', 'DRAFT', 'QUEUED', 90, 'u-employee', '提交任务'),
    event('task-running', 'QUEUED', 'ADMITTED', 88),
    event('task-running', 'ADMITTED', 'RUNNING', 85),
    event('task-succeeded', 'DRAFT', 'QUEUED', 600, 'u-employee', '提交任务'),
    event('task-succeeded', 'QUEUED', 'ADMITTED', 590),
    event('task-succeeded', 'ADMITTED', 'RUNNING', 588),
    event('task-succeeded', 'RUNNING', 'CHECKPOINTED', 560),
    event('task-succeeded', 'CHECKPOINTED', 'RUNNING', 558),
    event('task-succeeded', 'RUNNING', 'SUCCEEDED', 520, 'system:runner', '产物已上传'),
    event('task-failed', 'DRAFT', 'QUEUED', 700, 'u-employee', '提交任务'),
    event('task-failed', 'QUEUED', 'ADMITTED', 690),
    event('task-failed', 'ADMITTED', 'RUNNING', 688),
    event('task-failed', 'RUNNING', 'FAILED', 640, 'system:runner', '不可重试错误'),
    event('task-queued', 'DRAFT', 'QUEUED', 42, 'u-employee', '提交任务'),
    event('task-checkpointed', 'DRAFT', 'QUEUED', 300, 'u-employee', '提交任务'),
    event('task-checkpointed', 'QUEUED', 'ADMITTED', 298),
    event('task-checkpointed', 'ADMITTED', 'RUNNING', 290),
    event('task-checkpointed', 'RUNNING', 'CHECKPOINTED', 280),
    event('task-preempted', 'DRAFT', 'QUEUED', 320, 'u-employee', '提交任务'),
    event('task-preempted', 'QUEUED', 'ADMITTED', 318),
    event('task-preempted', 'ADMITTED', 'RUNNING', 300),
    event('task-preempted', 'RUNNING', 'CHECKPOINTED', 260),
    event('task-preempted', 'CHECKPOINTED', 'PREEMPTED', 255),
  ];
}

const codeDevSchema = {
  type: 'object' as const,
  required: ['repo_url', 'instruction', 'target_paths'],
  properties: {
    repo_url: {
      type: 'string' as const,
      format: 'uri' as const,
      title: '仓库地址',
      example: 'https://git.example.com/team/svc',
    },
    instruction: {
      type: 'string' as const,
      title: '任务说明',
      minLength: 5,
      maxLength: 4000,
      'ui:widget': 'textarea' as const,
      example: '为支付模块补齐异常分支单测',
    },
    target_paths: {
      type: 'array' as const,
      title: '目标路径',
      items: { type: 'string' as const },
      'ui:options': { maxItems: 20 },
      example: ['src/payments'],
    },
    branch: { type: 'string' as const, title: '分支', default: 'main' },
    test_command: {
      type: 'string' as const,
      title: '测试命令',
      'ui:group': 'advanced' as const,
    },
    base_image: {
      type: 'string' as const,
      title: '基础镜像',
      'ui:group': 'advanced' as const,
    },
  },
};

const docSchema = {
  type: 'object' as const,
  required: ['source_files', 'doc_template'],
  properties: {
    source_files: {
      type: 'array' as const,
      title: '源文件',
      items: { type: 'string' as const },
      'ui:widget': 'file' as const,
      'ui:options': { accept: ['.pdf', '.docx', '.md'], maxSizeMB: 50, maxItems: 10 },
      example: ['s3://team-docs/specs/prd-2026.docx'],
    },
    doc_template: {
      type: 'string' as const,
      title: '文档模板',
      enum: ['结构化摘要', '周报', '巡检清单'],
      example: '结构化摘要',
    },
    output_format: { type: 'string' as const, title: '输出格式', enum: ['md', 'docx'], default: 'md' },
    language: { type: 'string' as const, title: '语言', enum: ['zh', 'en'], default: 'zh' },
  },
};

const dataSchema = {
  type: 'object' as const,
  required: ['dataset_ref', 'query_or_sql'],
  properties: {
    dataset_ref: { type: 'string' as const, title: '数据集', example: 'warehouse.finance.weekly' },
    query_or_sql: {
      type: 'string' as const,
      title: '取数语句',
      'ui:widget': 'textarea' as const,
      minLength: 5,
      example: 'SELECT week, revenue FROM finance.weekly',
    },
    output_format: { type: 'string' as const, title: '输出格式', enum: ['csv', 'xlsx'], default: 'csv' },
    row_limit: { type: 'number' as const, title: '行数上限', minimum: 1, maximum: 100000, default: 10000 },
  },
};

export function createTemplates(): Template[] {
  return [
    {
      id: 'tpl-code-dev',
      name: '代码开发 · 标准模板',
      task_type: 'code_dev',
      version: 'v1.2.0',
      group: 'platform',
      description: '克隆仓库、按说明修改代码并运行测试，产出补丁与测试报告',
      roles: ['后端工程师', '前端工程师'],
      zero_code: false,
      params_schema: codeDevSchema,
      default_params: { branch: 'main', target_paths: [] },
      example_params: {
        repo_url: 'https://git.example.com/team/svc',
        instruction: '为支付模块补齐异常分支单测',
        target_paths: ['src/payments'],
        branch: 'main',
      },
      artifacts: ['patch.diff', 'test-report.xml'],
      est_duration_s: 1800,
      sensitivity: 'internal',
    },
    {
      id: 'tpl-code-eval',
      name: '评测套件批量执行',
      task_type: 'code_eval',
      version: 'v1.1.0',
      group: 'platform',
      description: '运行评测集并与基线对比，输出指标报告',
      roles: ['算法工程师', '测试工程师'],
      zero_code: false,
      params_schema: {
        type: 'object',
        required: ['suite_id', 'candidate_ref'],
        properties: {
          suite_id: { type: 'string', title: '评测集 ID', example: 'golden-set-v4' },
          candidate_ref: { type: 'string', title: '候选版本', example: 'refs/heads/feature-x' },
          baseline_ref: { type: 'string', title: '基线版本', example: 'refs/heads/main' },
          metrics: {
            type: 'array',
            title: '指标',
            items: { type: 'string' },
            'ui:options': { maxItems: 8 },
          },
          timeout_s: {
            type: 'integer',
            title: '超时（秒）',
            minimum: 60,
            maximum: 7200,
            multipleOf: 60,
            default: 3600,
          },
        },
      },
      default_params: { timeout_s: 3600 },
      example_params: { suite_id: 'golden-set-v4', candidate_ref: 'refs/heads/feature-x' },
      artifacts: ['metrics.json', 'report.md'],
      est_duration_s: 3600,
    },
    {
      id: 'tpl-review',
      name: '代码评审 · 规则集',
      task_type: 'review',
      version: 'v1.0.0',
      group: 'team',
      description: '按规则集审查代码，输出问题清单与严重度',
      roles: ['技术主管', '架构师'],
      zero_code: false,
      params_schema: {
        type: 'object',
        required: ['scope_paths', 'ruleset'],
        properties: {
          scope_paths: {
            type: 'array',
            title: '审查范围',
            items: { type: 'string' },
            'ui:options': { maxItems: 100 },
            example: ['src/'],
          },
          ruleset: {
            type: 'string',
            title: '规则集',
            enum: ['default', 'security', 'style'],
            example: 'security',
          },
          severity_threshold: {
            type: 'string',
            title: '严重度阈值',
            enum: ['low', 'medium', 'high'],
            default: 'medium',
          },
          language: { type: 'string', title: '语言', enum: ['auto', 'python', 'typescript'] },
        },
      },
      default_params: { severity_threshold: 'medium' },
      example_params: { scope_paths: ['src/'], ruleset: 'security' },
      artifacts: ['findings.json'],
      est_duration_s: 900,
    },
    {
      id: 'tpl-doc',
      name: '文档结构化（零代码）',
      task_type: 'doc',
      version: 'v2.0.1',
      group: 'platform',
      description: '上传文档，选择模板即可生成结构化摘要，适合产品/PMO/职能岗',
      roles: ['产品经理', '项目经理', '文档工程师'],
      zero_code: true,
      params_schema: docSchema,
      default_params: { output_format: 'md', language: 'zh' },
      example_params: {
        source_files: ['s3://team-docs/specs/prd-2026.docx'],
        doc_template: '结构化摘要',
        output_format: 'md',
        language: 'zh',
      },
      artifacts: ['structured.md', 'summary.json'],
      est_duration_s: 600,
      sensitivity: 'internal',
    },
    {
      id: 'tpl-data',
      name: '数据报表生成（零代码）',
      task_type: 'data',
      version: 'v1.3.0',
      group: 'platform',
      description: '选数据集、写一句取数需求，自动生成 CSV/Excel 报表',
      roles: ['数据分析师', '财务分析师', '销售运营'],
      zero_code: true,
      params_schema: dataSchema,
      default_params: { output_format: 'csv', row_limit: 10000 },
      example_params: {
        dataset_ref: 'warehouse.finance.weekly',
        query_or_sql: 'SELECT week, revenue FROM finance.weekly',
        output_format: 'csv',
        row_limit: 10000,
      },
      artifacts: ['report.csv', 'chart.png'],
      est_duration_s: 1200,
      sensitivity: 'confidential',
    },
    {
      id: 'tpl-data-sql',
      name: 'SQL 取数与高级过滤',
      task_type: 'data',
      version: 'v1.1.0',
      group: 'team',
      description: '技术岗模板：复杂过滤条件以 JSON 传入',
      roles: ['数据工程师'],
      zero_code: false,
      params_schema: {
        type: 'object',
        required: ['dataset_ref', 'query_or_sql'],
        properties: {
          ...dataSchema.properties,
          filters: {
            type: 'object',
            title: '过滤条件（JSON）',
            example: { region: ['cn-north'], active: true },
          },
        },
      },
      default_params: { output_format: 'csv' },
      example_params: {
        dataset_ref: 'warehouse.sales.orders',
        query_or_sql: 'SELECT * FROM sales.orders',
        filters: { region: ['cn-north'] },
      },
      artifacts: ['result.csv'],
      est_duration_s: 1800,
    },
  ];
}

export function createTenants(): Tenant[] {
  return [
    {
      id: 't-employee',
      owner_uid: 'u-employee',
      display_name: '员工个人租户',
      kind: 'employee',
      namespace: 'tidal-u-u-employee',
      quota: {
        max_concurrent: 20,
        daily_cpu_hours: 200,
        daily_tokens: 20_000_000,
        weight: 1,
        storage_gb: 100,
        mcp_calls_per_day: 5_000,
        egress_gb: 50,
      },
      status: 'active',
      created_at: minutesAgo(60 * 24 * 30),
      org_unit_id: null,
      bu: null,
      data_domain: null,
      sovereignty_profile: null,
    },
    {
      id: 't-team-data',
      owner_uid: 'u-data-admin',
      display_name: '数据平台团队',
      kind: 'team',
      namespace: 'tidal-t-data-platform',
      quota: {
        max_concurrent: 80,
        daily_cpu_hours: 800,
        daily_tokens: 80_000_000,
        weight: 1.5,
        storage_gb: 2_000,
        mcp_calls_per_day: 50_000,
        egress_gb: 500,
      },
      status: 'active',
      created_at: minutesAgo(60 * 24 * 20),
      org_unit_id: 'ou-data',
      bu: '数据平台部',
      data_domain: 'analytics',
      sovereignty_profile: 'cn-default',
    },
    {
      id: 't-team-fin',
      owner_uid: 'u-fin-admin',
      display_name: '财务分析团队',
      kind: 'team',
      namespace: 'tidal-t-finance',
      quota: {
        max_concurrent: 40,
        daily_cpu_hours: 400,
        daily_tokens: 40_000_000,
        weight: 1.2,
        storage_gb: 1_000,
        mcp_calls_per_day: 20_000,
        egress_gb: 200,
      },
      status: 'active',
      created_at: minutesAgo(60 * 24 * 10),
      org_unit_id: 'ou-fin',
      bu: '财务部',
      data_domain: 'finance',
      sovereignty_profile: 'cn-default',
    },
  ];
}

/** 后端 AuditEntryRead（seq/actor/resource_*），不是旧版 id/target 形状。 */
export function createAuditEntries(): AuditEntry[] {
  const actions = ['task.submitted', 'task.cancelled', 'tenant.updated', 'auth.login', 'tool.invoked'];
  const entries: AuditEntry[] = [];
  let prevHash = '0'.repeat(64);
  for (let index = 0; index < 12; index += 1) {
    const hash = `${(index + 11).toString(16).padStart(2, '0')}${'a'.repeat(62)}`;
    entries.push({
      seq: index + 1,
      ts: minutesAgo(30 + index * 45),
      tenant_id: index % 3 === 0 ? 't-team-data' : 't-employee',
      actor: index % 2 === 0 ? 'u-platform-admin' : 'u-employee',
      action: actions[index % actions.length],
      resource_type: index % 2 === 0 ? 'task' : 'tenant',
      resource_id: index % 2 === 0 ? 'task-loop' : 'tidal-cq',
      payload: { index },
      request_id: `req-${index + 1}`,
      ip: '127.0.0.1',
      hash,
      prev_hash: prevHash,
    });
    prevHash = hash;
  }
  return entries;
}

export function createWindowState(overrides: Partial<WindowState> = {}): WindowState {
  const now = new Date();
  return {
    open: true,
    state: 'OPEN',
    override: 'auto',
    next_transition: new Date(now.getTime() + 2 * 60 * MINUTE).toISOString(),
    drain_start: null,
    server_time: now.toISOString(),
    ...overrides,
  };
}

export function createHeadroom(overrides: Partial<HeadroomSnapshot> = {}): HeadroomSnapshot {
  const margins: Record<string, number> = {
    ttft: 0.62,
    tpot: 0.48,
    queue_depth: 0.73,
    kv_cache: 0.28,
    cpu: 0.55,
    mem: 0.64,
    psi: 0.41,
  };
  const headroom = Math.min(...Object.values(margins));
  return {
    ts: new Date().toISOString(),
    margins,
    headroom,
    window_open: true,
    admittable: headroom >= 0.35,
    pool_thresholds: { default: 0.35, tp8: 0.45 },
    ...overrides,
  };
}

export function createQueueSummary(overrides: Partial<QueueSummary> = {}): QueueSummary {
  return {
    queued: 42,
    running: 17,
    admitted_today: 230,
    completed_today: 201,
    queued_delta: 6,
    running_delta: -2,
    ...overrides,
  };
}

export function createMetrics(window: '1h' | '6h' | '24h'): ThroughputPoint[] {
  const config = {
    '1h': { points: 60, stepMs: MINUTE },
    '6h': { points: 72, stepMs: 5 * MINUTE },
    '24h': { points: 96, stepMs: 15 * MINUTE },
  }[window];
  const now = Date.now();
  return Array.from({ length: config.points }, (_, index) => {
    const wave = Math.sin(index / 6);
    return {
      ts: new Date(now - (config.points - index) * config.stepMs).toISOString(),
      queued: Math.round(40 + wave * 18 + (index % 7)),
      running: Math.round(18 + Math.cos(index / 5) * 6),
      completed: Math.round(12 + Math.max(0, wave) * 14),
    };
  });
}

function isoDay(offsetDays: number): string {
  // 与页面 RangePicker 一致使用本地日期，避免 UTC 跨日导致少一天。
  const date = new Date();
  date.setDate(date.getDate() - offsetDays);
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${date.getFullYear()}-${month}-${day}`;
}

/** Deterministic daily showback rows; mirrors the fixed metering API shape. */
export function createUsageDaily(days = 7): UsageDailyRow[] {
  return Array.from({ length: days }, (_, index) => {
    const dayOffset = days - 1 - index;
    const tasks = 18 + ((index * 7) % 13);
    const succeeded = Math.max(0, tasks - (index % 3));
    const tokensIn = 120_000 + index * 18_000;
    const tokensOut = 48_000 + index * 9_500;
    const cpuHours = 12.5 + index * 1.75;
    return {
      date: isoDay(dayOffset),
      tenant_id: 't-employee',
      task_count: tasks,
      succeeded,
      failed: tasks - succeeded,
      success_rate: tasks > 0 ? succeeded / tasks : 0,
      tokens_in: tokensIn,
      tokens_out: tokensOut,
      cpu_hours: cpuHours,
      cost_estimate: cpuHours * 2 + (tokensIn / 1000) * 0.5 + (tokensOut / 1000) * 1.5,
    };
  });
}

/** 工作流目录 mock：覆盖研发/职能/大型科技制造企业 四类代表性定义。 */
export function createWorkflowCatalog(): WorkflowCatalogEntry[] {
  const entry = (
    id: string,
    title: string,
    task_type: WorkflowCatalogEntry['task_type'],
    clearance: WorkflowCatalogEntry['clearance'],
    properties: WorkflowCatalogEntry['params_schema']['properties'],
    required: string[],
    example: Record<string, unknown>,
  ): WorkflowCatalogEntry => ({
    id,
    title,
    task_type,
    clearance,
    version: 1,
    step_count: 5,
    domain_cell: null,
    window: null,
    distribution_kinds: ['console'],
    params_schema: { type: 'object', required, properties },
    example_params: example,
  });
  return [
    entry(
      'US-301',
      '夜间多分支 MISRA 检查与补测',
      'code_eval',
      'L3',
      {
        project_space: { type: 'string', title: '项目空间' },
        branches: { type: 'array', title: '分支', items: { type: 'string' } },
      },
      ['project_space', 'branches'],
      { project_space: 'proj-demo', branches: ['main', 'release'] },
    ),
    entry(
      'US-333',
      '多工厂多情景排产建议',
      'data',
      'L2',
      {
        project_space: { type: 'string', title: '项目空间' },
        orders_uri: { type: 'string', title: '订单快照 URI', format: 'uri' },
      },
      ['project_space', 'orders_uri'],
      {
        project_space: 'proj-demo',
        orders_uri: 's3://tidal-artifacts/t1/orders.jsonl',
      },
    ),
    entry(
      'US-401',
      '夜间批量模型评测与指标对比',
      'code_eval',
      'L3',
      {
        candidate_refs: {
          type: 'array',
          title: '候选权重',
          items: { type: 'object' },
        },
      },
      ['candidate_refs'],
      { candidate_refs: [{ id: 'w-1', sha256: 'a'.repeat(64) }] },
    ),
    entry(
      'US-201',
      'PRD 结构化',
      'doc',
      'L2',
      {
        input_uris: { type: 'array', title: '输入文档', items: { type: 'string' } },
      },
      ['input_uris'],
      { input_uris: ['s3://tidal-artifacts/t1/prd.md'] },
    ),
  ];
}

export function createQuota(overrides: Partial<QuotaSnapshot> = {}): QuotaSnapshot {
  return {
    max_concurrent: 8,
    daily_cpu_hours_used: 21.5,
    daily_cpu_hours_limit: 48,
    daily_tokens_used: 1_850_000,
    daily_tokens_limit: 4_000_000,
    ...overrides,
  };
}

export function createUsageTop(): TenantUsageRow[] {
  const names = [
    '数据平台团队',
    '财务分析团队',
    '市场内容组',
    '客服支持团队',
    '算法评测组',
    '前端平台组',
    '法务合规组',
    '产品设计组',
    '销售运营组',
    'HR 共享服务',
  ];
  return names.map((display_name, index) => ({
    tenant_id: `t-team-${index + 1}`,
    display_name,
    tasks: 320 - index * 22,
    cpu_hours: 860 - index * 61,
    tokens: 18_400_000 - index * 1_120_000,
  }));
}