import { describe, expect, it } from 'vitest';
import type {
  AdoptionMetrics,
  FeedbackRecord,
  ReviewAction,
  ReviewItem,
  ShowbackMetrics,
  ValueMetrics,
} from '../src/api/reviewTypes';
import type { ApiEnvelope, PageMeta } from '../src/api/types';
import { tokenStore } from '../src/auth/tokenStore';
import { employeeSession, seedSession, tenantAdminSession } from './session';

const ORIGIN = 'http://localhost:3000/api/v1';

interface RawResponse<T> {
  status: number;
  body: ApiEnvelope<T>;
}

async function call<T>(path: string, init: RequestInit = {}): Promise<RawResponse<T>> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(tokenStore.accessToken ? { Authorization: `Bearer ${tokenStore.accessToken}` } : {}),
    ...(init.headers as Record<string, string> | undefined),
  };
  const response = await fetch(`${ORIGIN}${path}`, { ...init, headers });
  const body = (await response.json()) as ApiEnvelope<T>;
  return { status: response.status, body };
}

const validFeedback = {
  time_saved_hours: 2.5,
  quality_rating: 5,
  usefulness: 4,
  suggestions: '建议补充边界用例',
};

describe('审核 / 反馈 / 度量 MSW 契约（Spec 15 §5）', () => {
  it('待审队列按 owner 隔离且 high→medium→low 排序', async () => {
    seedSession(employeeSession);
    const mine = await call<ReviewItem[]>('/review/queue?state=pending');
    expect(mine.status).toBe(200);
    expect(mine.body.data?.every((item) => item.owner_uid === 'u-employee')).toBe(true);
    expect(mine.body.data?.map((item) => item.risk_level)).toEqual(['high', 'medium', 'low']);
    const meta = mine.body.meta as PageMeta;
    expect(meta.total).toBe(3);

    seedSession(tenantAdminSession);
    const theirs = await call<ReviewItem[]>('/review/queue');
    expect(theirs.body.data?.every((item) => item.owner_uid === 'u-tenant-admin')).toBe(true);
    expect(theirs.body.data?.map((item) => item.task_id)).toEqual(['task-review-tenant']);
  });

  it('风险筛选与分页生效', async () => {
    seedSession(employeeSession);
    const high = await call<ReviewItem[]>('/review/queue?risk=high&page=1&limit=10');
    expect(high.body.data?.map((item) => item.task_id)).toEqual(['task-review-high']);
  });

  it('采纳写入 review_state，重复采纳返回 409', async () => {
    seedSession(employeeSession);
    const adopted = await call<ReviewAction>('/review/task-review-high/adopt', {
      method: 'POST',
      body: JSON.stringify({}),
    });
    expect(adopted.status).toBe(200);
    expect(adopted.body.data?.review_state).toBe('adopted');
    expect(adopted.body.data?.adopted_at).toBeTruthy();
    const receipt = adopted.body.data?.distribution_receipt?.[0];
    expect(receipt?.state).toBeTruthy();
    expect(receipt?.mr_url ?? receipt?.commit ?? receipt?.uri).toBeTruthy();

    const history = await call<ReviewItem[]>('/review/queue?state=adopted');
    expect(history.body.data?.some((item) => item.task_id === 'task-review-high')).toBe(true);
    expect(history.body.data?.[0]?.distribution_receipt?.length).toBeGreaterThan(0);

    const again = await call<ReviewAction>('/review/task-review-high/adopt', {
      method: 'POST',
      body: JSON.stringify({}),
    });
    expect(again.status).toBe(409);
    expect(again.body.error?.code).toBe('INVALID_TRANSITION');

    const queue = await call<ReviewItem[]>('/review/queue');
    expect(queue.body.data?.some((item) => item.task_id === 'task-review-high')).toBe(false);
  });

  it('驳回附反馈重跑创建关联任务；缺反馈返回 400', async () => {
    seedSession(employeeSession);
    const missing = await call<ReviewAction>('/review/task-review-high/reject', {
      method: 'POST',
      body: JSON.stringify({ feedback: '', rerun: false }),
    });
    expect(missing.status).toBe(400);
    expect(missing.body.error?.code).toBe('VALIDATION_ERROR');

    const rejected = await call<ReviewAction>('/review/task-review-high/reject', {
      method: 'POST',
      body: JSON.stringify({ feedback: '修复幂等键与锁顺序', rerun: true }),
    });
    expect(rejected.status).toBe(200);
    expect(rejected.body.data?.review_state).toBe('rejected');
    expect(rejected.body.data?.rerun_task_id).toMatch(/^[0-9a-f]{32}$/);
  });

  it('修改后采纳保存 edited_artifact 且校验非空', async () => {
    seedSession(employeeSession);
    const empty = await call<ReviewAction>('/review/task-review-medium/adopt-with-edits', {
      method: 'POST',
      body: JSON.stringify({ edited_artifact: '' }),
    });
    expect(empty.status).toBe(400);

    const edited = await call<ReviewAction>('/review/task-review-medium/adopt-with-edits', {
      method: 'POST',
      body: JSON.stringify({ edited_artifact: '# 修订后的巡检报告' }),
    });
    expect(edited.status).toBe(200);
    expect(edited.body.data?.review_state).toBe('adopted_edited');
  });

  it('反馈存储与校验：越界星级 400，GET 可回读', async () => {
    seedSession(employeeSession);
    const created = await call<FeedbackRecord>('/tasks/task-review-high/feedback', {
      method: 'POST',
      body: JSON.stringify(validFeedback),
    });
    expect(created.status).toBe(201);
    expect(created.body.data).toMatchObject(validFeedback);

    const read = await call<FeedbackRecord>('/tasks/task-review-high/feedback');
    expect(read.status).toBe(200);
    expect(read.body.data?.quality_rating).toBe(5);

    const badRating = await call<FeedbackRecord>('/tasks/task-review-high/feedback', {
      method: 'POST',
      body: JSON.stringify({ ...validFeedback, quality_rating: 6 }),
    });
    expect(badRating.status).toBe(400);

    const badHours = await call<FeedbackRecord>('/tasks/task-review-high/feedback', {
      method: 'POST',
      body: JSON.stringify({ ...validFeedback, time_saved_hours: -1 }),
    });
    expect(badHours.status).toBe(400);
  });

  it('反馈 owner 隔离：他人任务返回 404', async () => {
    seedSession(tenantAdminSession);
    const denied = await call<FeedbackRecord>('/tasks/task-review-high/feedback', {
      method: 'POST',
      body: JSON.stringify(validFeedback),
    });
    expect(denied.status).toBe(404);
  });

  it('度量接口：采纳率公式、节省人时与部门排行', async () => {
    seedSession(employeeSession);
    const adoption = await call<AdoptionMetrics>('/metrics/adoption');
    expect(adoption.status).toBe(200);
    const data = adoption.body.data;
    if (!data) throw new Error('缺少 adoption 数据');
    expect(data.adoption_rate).toBeCloseTo(data.adopted / (data.adopted + data.rejected), 6);
    expect(data.trend.length).toBeGreaterThan(0);

    const value = await call<ValueMetrics>('/metrics/value');
    expect(value.body.data?.time_saved_hours).toBeGreaterThan(0);
    expect(value.body.data?.quality_avg).toBeGreaterThan(0);

    const showback = await call<ShowbackMetrics>('/metrics/showback');
    const departments = showback.body.data?.departments ?? [];
    expect(departments.length).toBeGreaterThan(0);
    expect(departments[0].time_saved_hours).toBeGreaterThanOrEqual(
      departments[1]?.time_saved_hours ?? 0,
    );
  });

  it('未认证访问审核队列返回 401', async () => {
    const anonymous = await call<ReviewItem[]>('/review/queue');
    expect(anonymous.status).toBe(401);
    expect(anonymous.body.error?.code).toBe('AUTH_REQUIRED');
  });
});