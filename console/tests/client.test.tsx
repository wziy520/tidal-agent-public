import { http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import {
  ApiError,
  getPage,
  onUnauthorized,
  refreshSession,
  requestEnvelope,
  requestText,
} from '../src/api/client';
import * as tasksApi from '../src/api/tasks';
import type { ApiEnvelope, Task } from '../src/api/types';
import { tokenStore } from '../src/auth/tokenStore';
import { server } from '../src/mocks/server';
import { notify } from '../src/utils/notify';
import { employeeSession, seedSession } from './session';

function envelope<T>(data: T | null, success = true): ApiEnvelope<T> {
  return { success, data, error: null, meta: null };
}

describe('API 客户端：信封解包与错误归一（TC-02）', () => {
  it('成功信封返回 data 且透传 meta', async () => {
    seedSession(employeeSession);
    const result = await tasksApi.get('task-running');
    expect(result.id).toBe('task-running');
    expect(result.state).toBe('RUNNING');
  });

  it('分页信封把 items 与 meta 解包为 Page', async () => {
    seedSession(employeeSession);
    const page = await getPage<Task>('/tasks', { page: 2, limit: 5 });
    expect(page.items).toHaveLength(5);
    expect(page.meta.total).toBeGreaterThan(20);
    expect(page.meta.page).toBe(2);
    expect(page.meta.limit).toBe(5);
  });

  it('错误信封抛 ApiError，429 同时触发配额 toast', async () => {
    seedSession(employeeSession);
    const errorSpy = vi.spyOn(notify, 'error');
    const payload = {
      task_type: 'doc' as const,
      title: '触发配额限制的任务',
      params: {},
      priority: 50,
      deadline: null,
    };
    await expect(tasksApi.create(payload, 'key-429')).rejects.toMatchObject({
      code: 'QUOTA_EXCEEDED',
      status: 429,
    });
    expect(errorSpy).toHaveBeenCalledWith('配额不足，保留表单内容');
  });

  it('401 且刷新失败时广播 unauthorized 且不 toast', async () => {
    tokenStore.saveRefreshToken('not-a-valid-refresh');
    const errorSpy = vi.spyOn(notify, 'error');
    const unauthorizedSpy = vi.fn();
    const unsubscribe = onUnauthorized(unauthorizedSpy);
    await expect(tasksApi.get('task-running')).rejects.toMatchObject({ status: 401 });
    expect(unauthorizedSpy).toHaveBeenCalled();
    expect(errorSpy).not.toHaveBeenCalled();
    expect(tokenStore.accessToken).toBeNull();
    unsubscribe();
  });

  it('401 后单飞刷新成功并重放原请求一次', async () => {
    tokenStore.saveRefreshToken('refresh-valid');
    let taskCalls = 0;
    server.use(
      http.get('*/api/v1/tasks/task-running', () => {
        taskCalls += 1;
        if (taskCalls === 1) {
          return HttpResponse.json(
            { success: false, data: null, error: { code: 'AuthError', message: '过期' }, meta: null },
            { status: 401 },
          );
        }
        return HttpResponse.json(envelope({ id: 'task-running', state: 'RUNNING' }));
      }),
    );
    const result = await requestEnvelope<Partial<Task>>('/tasks/task-running');
    expect(result.data).toMatchObject({ id: 'task-running' });
    expect(taskCalls).toBe(2);
    expect(tokenStore.accessToken).not.toBeNull();
  });

  it('并发刷新只发出一次 /auth/refresh', async () => {
    tokenStore.saveRefreshToken('refresh-valid');
    let refreshCalls = 0;
    server.use(
      http.post('*/api/v1/auth/refresh', async ({ request }) => {
        refreshCalls += 1;
        const body = (await request.json()) as { refresh_token: string };
        const user = employeeSession;
        return HttpResponse.json({
          success: true,
          data: {
            access_token: 'new-access-token',
            refresh_token: body.refresh_token,
            expires_in: 3600,
            user,
          },
          error: null,
          meta: null,
        });
      }),
    );
    const [first, second] = await Promise.all([refreshSession(), refreshSession()]);
    expect(refreshCalls).toBe(1);
    expect(first.access_token).toBe('new-access-token');
    expect(second.access_token).toBe('new-access-token');
  });

  it('文本下载 401 时同样单飞刷新并重放', async () => {
    tokenStore.saveRefreshToken('refresh-text');
    let textCalls = 0;
    server.use(
      http.get('*/api/v1/tasks/t/logs/download', () => {
        textCalls += 1;
        if (textCalls === 1) {
          return HttpResponse.json(
            { success: false, data: null, error: { code: 'AUTH_REQUIRED', message: '过期' }, meta: null },
            { status: 401 },
          );
        }
        return HttpResponse.text('line-1\nline-2');
      }),
      http.post('*/api/v1/auth/refresh', () =>
        HttpResponse.json({
          success: true,
          data: {
            access_token: 'fresh-access',
            refresh_token: 'refresh-rotated',
            expires_in: 3600,
            user: employeeSession,
          },
          error: null,
          meta: null,
        }),
      ),
    );
    await expect(requestText('/tasks/t/logs/download')).resolves.toBe('line-1\nline-2');
    expect(textCalls).toBe(2);
    expect(tokenStore.accessToken).toBe('fresh-access');
  });

  it('超时映射为 Timeout ApiError', async () => {
    vi.useFakeTimers();
    server.use(
      http.get('*/api/v1/tasks/slow', async () => {
        await new Promise((resolve) => setTimeout(resolve, 60_000));
        return HttpResponse.json(envelope({ id: 'slow' }));
      }),
    );
    const promise = requestEnvelope('/tasks/slow');
    const assertion = expect(promise).rejects.toMatchObject({ code: 'Timeout', status: 0 });
    await vi.advanceTimersByTimeAsync(15_001);
    await assertion;
    vi.useRealTimers();
  });

  it('ApiError 携带请求 ID 与 409 既有任务详情', async () => {
    seedSession(employeeSession);
    server.use(
      http.post('*/api/v1/tasks', () =>
        HttpResponse.json(
          {
            success: false,
            data: { task_id: 'task-existing' },
            error: { code: 'IDEMPOTENCY_CONFLICT', message: '相同任务已存在' },
            meta: null,
          },
          { status: 409, headers: { 'X-Request-Id': 'req-409' } },
        ),
      ),
    );
    try {
      await tasksApi.create(
        { task_type: 'doc', title: '重复任务', params: {}, priority: 50, deadline: null },
        'dup-key',
      );
      throw new Error('应当抛出 ApiError');
    } catch (error) {
      expect(error).toBeInstanceOf(ApiError);
      const apiError = error as ApiError;
      expect(apiError.code).toBe('IDEMPOTENCY_CONFLICT');
      expect(apiError.requestId).toBe('req-409');
      expect(apiError.details).toEqual({ task_id: 'task-existing' });
    }
  });
});