import { http } from 'msw';
import type {
  FeedbackRecord,
  ReviewAction,
  ReviewActionKind,
  ReviewDetail,
  ReviewDistributionReceipt,
  ReviewItem,
  ReviewState,
  RiskLevel,
} from '../api/reviewTypes';
import { createUuid } from '../utils/idempotency';
import { fail, maybeDelay, requireUser, respondOk } from './httpUtils';
import {
  createAdoptionMetrics,
  createReviewItems,
  createShowbackMetrics,
  createValueMetrics,
  currentPeriod,
} from './reviewFixtures';

/**
 * Spec 15 mock：审核队列 / 采纳-驳回 / 用户度量反馈 / showback 度量。
 * 全部走统一信封；队列严格 owner 隔离，风险排序 high→medium→low。
 */

let reviewItems: ReviewItem[] = createReviewItems();
let feedbackRecords: FeedbackRecord[] = [];

export function resetReviewStore(): void {
  reviewItems = createReviewItems();
  feedbackRecords = [];
}

const RISK_LEVELS: readonly RiskLevel[] = ['high', 'medium', 'low'];
const REVIEW_STATES: readonly ReviewState[] = [
  'pending',
  'adopted',
  'rejected',
  'adopted_edited',
];
const RISK_ORDER: Record<RiskLevel, number> = { high: 0, medium: 1, low: 2 };
const MAX_SUGGESTIONS = 2_000;
const MAX_TIME_SAVED_HOURS = 10_000;

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isRisk(value: string | null): value is RiskLevel {
  return value !== null && RISK_LEVELS.includes(value as RiskLevel);
}

function isReviewState(value: string | null): value is ReviewState {
  return value !== null && REVIEW_STATES.includes(value as ReviewState);
}

function findOwned(taskId: string, ownerUid: string): ReviewItem | undefined {
  return reviewItems.find(
    (item) => item.task_id === taskId && item.owner_uid === ownerUid,
  );
}

function replaceReview(next: ReviewItem): void {
  reviewItems = reviewItems.map((item) => (item.id === next.id ? next : item));
}

function toAction(
  item: ReviewItem,
  action: ReviewActionKind,
  extra: Partial<ReviewAction> = {},
): ReviewAction {
  return {
    task_id: item.task_id,
    action,
    review_state: item.review_state,
    adopted_at: item.adopted_at,
    distribution: [],
    distribution_receipt: item.distribution_receipt ?? [],
    ...extra,
  };
}

/** Adopted code artifacts get an MR receipt; docs get a file-sync URI. */
function adoptionReceipt(item: ReviewItem): ReviewDistributionReceipt {
  const planned = item.distribution?.[0];
  if (item.task_type === 'doc' || item.task_type === 'data' || planned?.kind === 'file_sync') {
    const uri = `memory://tenants/${item.tenant_id}/users/${item.owner_uid}/adopted/${item.task_id}.md`;
    return {
      distribution_id: `dist-${item.task_id.slice(0, 8)}`,
      kind: 'file_sync',
      state: 'delivered',
      result_ref: uri,
      uri,
      target: { kind: 'file_sync', path_prefix: `adopted/${item.task_id}` },
    };
  }
  const mrUrl = `https://git.example.com/org/demo/-/merge_requests/${item.id.length}`;
  return {
    distribution_id: `dist-${item.task_id.slice(0, 8)}`,
    kind: 'git_push',
    state: 'conflict_mr',
    result_ref: mrUrl,
    mr_url: mrUrl,
    target: planned ?? {
      kind: 'git_push',
      host: 'git.example.com',
      repo: 'org/demo',
      branch: 'main',
      create_mr: true,
    },
  };
}

function toDetail(item: ReviewItem): ReviewDetail {
  const iso = item.created_at;
  return {
    ...item,
    task: {
      id: item.task_id,
      tenant_id: item.tenant_id,
      owner_uid: item.owner_uid,
      task_type: item.task_type,
      title: item.title,
      params: {},
      priority: 50,
      deadline: null,
      idempotency_key: null,
      state: 'SUCCEEDED',
      attempts: 1,
      max_attempts: 3,
      checkpoint_uri: null,
      checkpoint_step: 0,
      result_uri: item.artifact_uri,
      error: null,
      est_cpu: 2,
      est_mem_gb: 4,
      est_duration_s: 1800,
      tokens_used: 0,
      cpu_seconds: 0,
      created_at: iso,
      updated_at: iso,
      queued_at: iso,
      started_at: iso,
      finished_at: iso,
      queue_position: null,
    },
    artifacts: [
      {
        name: 'patch.diff',
        path: 'patch.diff',
        kind: 'file',
        size: 128,
        sha256: 'a'.repeat(64),
      },
    ],
    steps: [
      {
        task_id: item.task_id,
        from_state: 'QUEUED',
        to_state: 'RUNNING',
        ts: iso,
        reason: 'scheduled',
        actor: 'system',
      },
      {
        task_id: item.task_id,
        from_state: 'RUNNING',
        to_state: 'SUCCEEDED',
        ts: iso,
        reason: 'completed',
        actor: 'system',
      },
    ],
    risk_flags: [
      {
        code: 'code_change',
        level: item.risk_level,
        message: '代码变更需人工合入决策',
      },
    ],
    edited_artifact: null,
  };
}

function paginate<T>(items: T[], page: number, limit: number) {
  const safePage = Math.max(1, Number.isFinite(page) ? page : 1);
  const safeLimit = Math.min(200, Math.max(1, Number.isFinite(limit) ? limit : 20));
  const start = (safePage - 1) * safeLimit;
  return {
    items: items.slice(start, start + safeLimit),
    meta: { total: items.length, page: safePage, limit: safeLimit },
  };
}

function validateFeedback(body: Record<string, unknown>): string | null {
  const hours = body.time_saved_hours;
  if (
    hours !== undefined &&
    (typeof hours !== 'number' ||
      !Number.isFinite(hours) ||
      hours < 0 ||
      hours > MAX_TIME_SAVED_HOURS)
  ) {
    return `time_saved_hours 必须为 0–${MAX_TIME_SAVED_HOURS} 的数值`;
  }
  const quality = body.quality_rating;
  if (
    quality !== undefined &&
    (typeof quality !== 'number' || !Number.isInteger(quality) || quality < 1 || quality > 5)
  ) {
    return 'quality_rating 必须为 1–5 的整数';
  }
  const usefulness = body.usefulness;
  if (
    usefulness !== undefined &&
    (typeof usefulness !== 'number' ||
      !Number.isInteger(usefulness) ||
      usefulness < 1 ||
      usefulness > 5)
  ) {
    return 'usefulness 必须为 1–5 的整数';
  }
  if (
    body.suggestions !== undefined &&
    (typeof body.suggestions !== 'string' || body.suggestions.length > MAX_SUGGESTIONS)
  ) {
    return `suggestions 必须为不超过 ${MAX_SUGGESTIONS} 字符的字符串`;
  }
  const hasMetric = hours !== undefined || quality !== undefined || usefulness !== undefined;
  const hasSuggestion =
    typeof body.suggestions === 'string' && body.suggestions.trim().length > 0;
  if (!hasMetric && !hasSuggestion) {
    return '至少填写一项度量或改进建议';
  }
  return null;
}

export const reviewHandlers = [
  http.get('*/api/v1/review/queue', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const url = new URL(request.url);
    const stateParam = url.searchParams.get('state');
    const riskParam = url.searchParams.get('risk');
    if (
      stateParam !== null &&
      stateParam !== '' &&
      stateParam !== 'all' &&
      !isReviewState(stateParam)
    ) {
      return fail('VALIDATION_ERROR', 'state 不合法', 400);
    }
    if (riskParam !== null && riskParam !== '' && !isRisk(riskParam)) {
      return fail('VALIDATION_ERROR', 'risk 不合法', 400);
    }
    const matchesState = (item: ReviewItem): boolean => {
      if (!stateParam) return item.review_state === 'pending';
      if (stateParam === 'all') return true;
      if (stateParam === 'adopted') {
        return item.review_state === 'adopted' || item.review_state === 'adopted_edited';
      }
      return item.review_state === stateParam;
    };
    const filtered = reviewItems
      .filter((item) => item.owner_uid === user.uid)
      .filter(matchesState)
      .filter((item) => (riskParam ? item.risk_level === riskParam : true))
      .sort(
        (a, b) =>
          RISK_ORDER[a.risk_level] - RISK_ORDER[b.risk_level] ||
          b.created_at.localeCompare(a.created_at),
      );
    const { items, meta } = paginate(
      filtered,
      Number(url.searchParams.get('page') ?? 1),
      Number(url.searchParams.get('limit') ?? 50),
    );
    return respondOk(items, meta);
  }),

  http.post('*/api/v1/review/:taskId/adopt', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const item = findOwned(String(params.taskId), user.uid);
    if (!item) return fail('NOT_FOUND', '审核产物不存在或无权访问', 404);
    if (item.review_state !== 'pending') {
      return fail('INVALID_TRANSITION', '当前审核状态不允许采纳', 409);
    }
    const now = new Date().toISOString();
    const receipt = adoptionReceipt(item);
    const next: ReviewItem = {
      ...item,
      review_state: 'adopted',
      adopted_at: now,
      distribution_receipt: [receipt],
    };
    replaceReview(next);
    return respondOk(
      toAction(next, 'adopt', { distribution_receipt: [receipt] }),
    );
  }),

  http.post('*/api/v1/review/:taskId/reject', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const item = findOwned(String(params.taskId), user.uid);
    if (!item) return fail('NOT_FOUND', '审核产物不存在或无权访问', 404);
    if (item.review_state !== 'pending') {
      return fail('INVALID_TRANSITION', '当前审核状态不允许驳回', 409);
    }
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    if (!isObject(body)) return fail('VALIDATION_ERROR', '请求体必须是对象', 400);
    const feedback = typeof body.feedback === 'string' ? body.feedback.trim() : '';
    if (feedback.length < 1 || feedback.length > MAX_SUGGESTIONS) {
      return fail('VALIDATION_ERROR', `feedback 长度必须为 1–${MAX_SUGGESTIONS} 个字符`, 400);
    }
    if (body.rerun !== undefined && typeof body.rerun !== 'boolean') {
      return fail('VALIDATION_ERROR', 'rerun 必须是布尔值', 400);
    }
    const rerun = body.rerun === true;
    const next: ReviewItem = {
      ...item,
      review_state: 'rejected',
      adopted_at: null,
      rejected_at: new Date().toISOString(),
      rejection_feedback: feedback,
      distribution_receipt: [],
    };
    replaceReview(next);
    return respondOk(
      toAction(next, 'reject', {
        feedback,
        rerun_task_id: rerun ? createUuid().replace(/-/g, '') : null,
      }),
    );
  }),

  http.post('*/api/v1/review/:taskId/adopt-with-edits', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const item = findOwned(String(params.taskId), user.uid);
    if (!item) return fail('NOT_FOUND', '审核产物不存在或无权访问', 404);
    if (item.review_state !== 'pending') {
      return fail('INVALID_TRANSITION', '当前审核状态不允许修改后采纳', 409);
    }
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    if (!isObject(body)) return fail('VALIDATION_ERROR', '请求体必须是对象', 400);
    const edited = typeof body.edited_artifact === 'string' ? body.edited_artifact : '';
    if (edited.trim().length < 1) {
      return fail('VALIDATION_ERROR', 'edited_artifact 不能为空', 400);
    }
    const receipt = adoptionReceipt(item);
    const next: ReviewItem = {
      ...item,
      review_state: 'adopted_edited',
      adopted_at: new Date().toISOString(),
      distribution_receipt: [receipt],
    };
    replaceReview(next);
    return respondOk(
      toAction(next, 'adopt_with_edits', { distribution_receipt: [receipt] }),
    );
  }),

  http.get('*/api/v1/review/:taskId', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const item = findOwned(String(params.taskId), user.uid);
    if (!item) return fail('NOT_FOUND', '审核产物不存在或无权访问', 404);
    return respondOk(toDetail(item));
  }),

  http.post('*/api/v1/tasks/:taskId/feedback', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const taskId = String(params.taskId);
    const item = findOwned(taskId, user.uid);
    if (!item) return fail('NOT_FOUND', '任务不存在或无权访问', 404);
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    if (!isObject(body)) return fail('VALIDATION_ERROR', '请求体必须是对象', 400);
    const error = validateFeedback(body);
    if (error) return fail('VALIDATION_ERROR', error, 400);
    const record: FeedbackRecord = {
      id: `fb-${createUuid().slice(0, 8)}`,
      owner_uid: user.uid,
      tenant_id: user.tenantId,
      task_id: taskId,
      time_saved_hours: typeof body.time_saved_hours === 'number' ? body.time_saved_hours : null,
      quality_rating: typeof body.quality_rating === 'number' ? body.quality_rating : null,
      usefulness: typeof body.usefulness === 'number' ? body.usefulness : null,
      suggestions: (body.suggestions as string | undefined) ?? '',
      created_at: new Date().toISOString(),
    };
    feedbackRecords = [
      ...feedbackRecords.filter(
        (existing) => !(existing.task_id === taskId && existing.owner_uid === user.uid),
      ),
      record,
    ];
    return respondOk(record, null, 201);
  }),

  http.get('*/api/v1/tasks/:taskId/feedback', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const taskId = String(params.taskId);
    const record = feedbackRecords.find(
      (existing) => existing.task_id === taskId && existing.owner_uid === user.uid,
    );
    if (!record) return fail('NOT_FOUND', '该任务尚无反馈', 404);
    return respondOk(record);
  }),

  http.get('*/api/v1/metrics/adoption', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const period = new URL(request.url).searchParams.get('period') ?? currentPeriod();
    return respondOk(createAdoptionMetrics(period));
  }),

  http.get('*/api/v1/metrics/value', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const period = new URL(request.url).searchParams.get('period') ?? currentPeriod();
    return respondOk(createValueMetrics(period));
  }),

  http.get('*/api/v1/metrics/showback', async ({ request }) => {
    await maybeDelay();
    if (!requireUser(request)) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const period = new URL(request.url).searchParams.get('period') ?? currentPeriod();
    return respondOk(createShowbackMetrics(period));
  }),
];