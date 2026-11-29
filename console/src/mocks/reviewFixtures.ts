import type {
  AdoptionMetrics,
  AdoptionTrendPoint,
  DepartmentShowback,
  ReviewItem,
  ShowbackMetrics,
  ValueMetrics,
} from '../api/reviewTypes';

/** Spec 15 fixtures：待审产物 / 度量 / showback（无后端也可演示）。 */

const MINUTE = 60_000;

function iso(offsetMs: number): string {
  return new Date(Date.now() + offsetMs).toISOString();
}

function minutesAgo(minutes: number): string {
  return iso(-minutes * MINUTE);
}

function dayBefore(days: number): string {
  const date = new Date();
  date.setUTCDate(date.getUTCDate() - days);
  return date.toISOString().slice(0, 10);
}

export function currentPeriod(): string {
  const now = new Date();
  return `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, '0')}`;
}

export function createReviewItems(): ReviewItem[] {
  return [
    {
      id: 'rv-high-1',
      task_id: 'task-review-high',
      tenant_id: 't-employee',
      owner_uid: 'u-employee',
      title: '支付回调幂等修复',
      task_type: 'review',
      artifact_uri: 's3://tidal-artifacts/t-employee/task-review-high/patch.diff',
      diff_summary: [
        'diff --git a/src/payments/callback.py b/src/payments/callback.py',
        '@@ -42,6 +42,8 @@ def handle_callback(event):',
        '-    lock = acquire(event.id)',
        '+    lock = acquire(event.id, timeout=5)',
        '+    if lock is None:',
        '+        raise RetryableError("duplicate callback")',
      ].join('\n'),
      document_preview: null,
      ai_self_review: '发现 2 处并发幂等风险，建议合入前确认幂等键与锁顺序。',
      risk_level: 'high',
      review_state: 'pending',
      created_at: minutesAgo(150),
      adopted_at: null,
      distribution: [
        {
          kind: 'git_push',
          host: 'git.example.com',
          repo: 'org/demo',
          branch: 'main',
          create_mr: true,
        },
      ],
      distribution_receipt: [],
    },
    {
      id: 'rv-medium-1',
      task_id: 'task-review-medium',
      tenant_id: 't-employee',
      owner_uid: 'u-employee',
      title: '接口文档一致性巡检报告',
      task_type: 'doc',
      artifact_uri: 's3://tidal-artifacts/t-employee/task-review-medium/structured.md',
      diff_summary: '文档变更摘要：新增 3 个字段说明，修订 1 处错误码。',
      document_preview: [
        '# 接口文档一致性巡检报告',
        '',
        '- 检查接口：24 个',
        '- 发现差异：3 处字段描述',
        '- 结论：需人工确认后同步',
      ].join('\n'),
      ai_self_review: '接口字段描述有 3 处与实现不一致，其余结构与基线一致。',
      risk_level: 'medium',
      review_state: 'pending',
      created_at: minutesAgo(90),
      adopted_at: null,
      distribution: [
        { kind: 'file_sync', path_prefix: 'adopted/task-review-medium' },
      ],
      distribution_receipt: [],
    },
    {
      id: 'rv-low-1',
      task_id: 'task-review-low',
      tenant_id: 't-employee',
      owner_uid: 'u-employee',
      title: '夜间批量补全单元测试',
      task_type: 'code_dev',
      artifact_uri: 's3://tidal-artifacts/t-employee/task-review-low/tests.diff',
      diff_summary: [
        'diff --git a/tests/test_retry.py b/tests/test_retry.py',
        '@@ -0,0 +1,12 @@',
        '+def test_retry_backoff():',
        '+    assert retry_policy(3).backoff_ms == [100, 200, 400]',
      ].join('\n'),
      document_preview: null,
      ai_self_review: '新增 12 个单元测试，全部通过，覆盖率 +3.2%。',
      risk_level: 'low',
      review_state: 'pending',
      created_at: minutesAgo(30),
      adopted_at: null,
      distribution: [
        {
          kind: 'git_push',
          host: 'git.example.com',
          repo: 'org/demo',
          branch: 'main',
          create_mr: true,
        },
      ],
      distribution_receipt: [],
    },
    {
      id: 'rv-tenant-high',
      task_id: 'task-review-tenant',
      tenant_id: 't-team-data',
      owner_uid: 'u-tenant-admin',
      title: '租户管理员专属产物',
      task_type: 'review',
      artifact_uri: 's3://tidal-artifacts/t-team-data/task-review-tenant/findings.json',
      diff_summary: '@@ -1,2 +1,2 @@ 风险阈值调整',
      document_preview: null,
      ai_self_review: '租户数据管道风险扫描完成，1 处高风险需确认。',
      risk_level: 'high',
      review_state: 'pending',
      created_at: minutesAgo(60),
      adopted_at: null,
      distribution: [
        {
          kind: 'git_push',
          host: 'git.example.com',
          repo: 'org/demo',
          branch: 'main',
          create_mr: true,
        },
      ],
      distribution_receipt: [],
    },
    {
      id: 'rv-adopted-old',
      task_id: 'task-review-adopted',
      tenant_id: 't-employee',
      owner_uid: 'u-employee',
      title: '昨日已采纳的文档整理',
      task_type: 'doc',
      artifact_uri: 's3://tidal-artifacts/t-employee/task-review-adopted/structured.md',
      diff_summary: '文档结构整理完成。',
      document_preview: '# 已采纳产物',
      ai_self_review: '结构整理完成，无风险。',
      risk_level: 'low',
      review_state: 'adopted',
      created_at: minutesAgo(1_500),
      adopted_at: minutesAgo(1_440),
      distribution: [
        { kind: 'file_sync', path_prefix: 'adopted/task-review-adopted' },
      ],
      distribution_receipt: [
        {
          distribution_id: 'dist-file-old',
          kind: 'file_sync',
          state: 'delivered',
          result_ref:
            'memory://tenants/t-employee/users/u-employee/adopted/task-review-adopted/structured.md',
          uri: 'memory://tenants/t-employee/users/u-employee/adopted/task-review-adopted/structured.md',
          target: { kind: 'file_sync', path_prefix: 'adopted/task-review-adopted' },
        },
      ],
    },
    {
      id: 'rv-adopted-mr',
      task_id: 'task-review-adopted-mr',
      tenant_id: 't-employee',
      owner_uid: 'u-employee',
      title: '已合入支付回调修复',
      task_type: 'review',
      artifact_uri: 's3://tidal-artifacts/t-employee/task-review-adopted-mr/patch.diff',
      diff_summary: [
        'diff --git a/src/payments/callback.py b/src/payments/callback.py',
        '+    lock = acquire(event.id, timeout=5)',
      ].join('\n'),
      document_preview: null,
      ai_self_review: '并发幂等修复已合入主干，MR 已创建。',
      risk_level: 'medium',
      review_state: 'adopted',
      created_at: minutesAgo(900),
      adopted_at: minutesAgo(840),
      distribution: [
        {
          kind: 'git_push',
          host: 'git.example.com',
          repo: 'org/demo',
          branch: 'main',
          create_mr: true,
        },
      ],
      distribution_receipt: [
        {
          distribution_id: 'dist-mr-old',
          kind: 'git_push',
          state: 'conflict_mr',
          result_ref: 'https://git.example.com/org/demo/-/merge_requests/7',
          mr_url: 'https://git.example.com/org/demo/-/merge_requests/7',
          target: {
            kind: 'git_push',
            host: 'git.example.com',
            repo: 'org/demo',
            branch: 'main',
            create_mr: true,
          },
        },
      ],
    },
  ];
}

function trendPoint(index: number, adopted: number, rejected: number): AdoptionTrendPoint {
  const total = adopted + rejected;
  return {
    date: dayBefore(13 - index),
    adoption_rate: total > 0 ? adopted / total : 0,
    adopted,
    rejected,
  };
}

export function createAdoptionMetrics(period: string = currentPeriod()): AdoptionMetrics {
  const trend = Array.from({ length: 14 }, (_, index) =>
    trendPoint(index, 4 + (index % 5), 1 + (index % 3)),
  );
  const adopted = 72;
  const rejected = 28;
  return {
    period,
    adopted,
    rejected,
    pending: 12,
    decided: adopted + rejected,
    adoption_rate: adopted / (adopted + rejected),
    delivered: 120,
    delivery_adoption_rate: adopted / 120,
    trend,
  };
}

export function createValueMetrics(period: string = currentPeriod()): ValueMetrics {
  return {
    period,
    time_saved_hours: 186.5,
    hours_saved: 186.5,
    task_count: 120,
    succeeded_count: 130,
    adopted_count: 72,
    coefficient_hours: 120,
    feedback_hours: 66.5,
    feedback_tasks: 60,
    quality_avg: 4.6,
    usefulness_avg: 4.4,
    feedback_count: 84,
    adopted_task_count: 72,
    adopted_hours_saved: 142.5,
    candidate_hours_saved: 186.5,
  };
}

export function createShowbackMetrics(period: string = currentPeriod()): ShowbackMetrics {
  const departments: DepartmentShowback[] = [
    {
      department: '平台研发部',
      tenant_count: 3,
      task_count: 68,
      adopted: 55,
      adoption_rate: 55 / 68,
      time_saved_hours: 96.5,
      quality_avg: 4.7,
    },
    {
      department: '数据平台部',
      tenant_count: 2,
      task_count: 54,
      adopted: 39,
      adoption_rate: 39 / 54,
      time_saved_hours: 54.2,
      quality_avg: 4.6,
    },
    {
      department: '财务分析部',
      tenant_count: 1,
      task_count: 28,
      adopted: 18,
      adoption_rate: 18 / 28,
      time_saved_hours: 35.8,
      quality_avg: 4.3,
    },
  ];
  return {
    period,
    departments,
    trend: createAdoptionMetrics(period).trend,
  };
}