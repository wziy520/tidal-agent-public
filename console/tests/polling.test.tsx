import type { ReactNode } from 'react';
import { QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import * as tasksApi from '../src/api/tasks';
import type { Task, TaskLogChunk } from '../src/api/types';
import { useTask, useTaskLogs } from '../src/hooks/useTask';
import { createTasks } from '../src/mocks/fixtures';
import { createTestQueryClient } from './renderWithProviders';

function wrapperFor(queryClient: ReturnType<typeof createTestQueryClient>) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
}

afterEach(() => {
  vi.useRealTimers();
});

describe('详情与日志轮询（TC-11/TC-12）', () => {
  it('任务详情非终态每 5s 轮询，进入 SUCCEEDED 后停止', async () => {
    vi.useFakeTimers();
    const running: Task = { ...createTasks()[0], state: 'RUNNING' };
    const succeeded: Task = { ...running, state: 'SUCCEEDED' };
    const getSpy = vi
      .spyOn(tasksApi, 'get')
      .mockResolvedValueOnce(running)
      .mockResolvedValue(succeeded);
    const queryClient = createTestQueryClient();

    const { result } = renderHook(() => useTask('task-loop'), {
      wrapper: wrapperFor(queryClient),
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.data?.state).toBe('RUNNING');
    expect(getSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(result.current.data?.state).toBe('SUCCEEDED');
    expect(getSpy).toHaveBeenCalledTimes(2);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(getSpy).toHaveBeenCalledTimes(2);
  });

  it('日志轮询 3s，任务终态（active=false）后停止', async () => {
    vi.useFakeTimers();
    const chunk: TaskLogChunk = { lines: ['one'], truncated: false, cursor: '1' };
    const logsSpy = vi.spyOn(tasksApi, 'logs').mockResolvedValue(chunk);
    const queryClient = createTestQueryClient();

    const { rerender } = renderHook(({ active }: { active: boolean }) => useTaskLogs('task-1', active, 100), {
      initialProps: { active: true },
      wrapper: wrapperFor(queryClient),
    });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(logsSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3_000);
    });
    expect(logsSpy).toHaveBeenCalledTimes(2);

    rerender({ active: false });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(12_000);
    });
    expect(logsSpy).toHaveBeenCalledTimes(2);
  });

  it('最终一致性：终态任务不再发起下一次请求', async () => {
    vi.useFakeTimers();
    const failed: Task = { ...createTasks()[4], state: 'FAILED' };
    const getSpy = vi.spyOn(tasksApi, 'get').mockResolvedValue(failed);
    const queryClient = createTestQueryClient();
    const { result } = renderHook(() => useTask(failed.id), { wrapper: wrapperFor(queryClient) });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.data?.state).toBe('FAILED');
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(getSpy).toHaveBeenCalledTimes(1);
  });
});