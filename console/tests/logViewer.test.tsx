import { act, fireEvent, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../src/api/client';
import { queryKeys } from '../src/api/queryKeys';
import * as tasksApi from '../src/api/tasks';
import type { TaskLogChunk } from '../src/api/types';
import { TaskLogViewer } from '../src/components/tasks/TaskLogViewer';
import { renderWithProviders } from './renderWithProviders';

const chunk: TaskLogChunk = {
  lines: ['\u001b[32m[ok]\u001b[0m checkpoint saved step 3', '<script>alert("xss")</script> 纯文本日志'],
  truncated: true,
  cursor: '2',
};

describe('日志查看器（TC-12）', () => {
  it('渲染尾部日志、截断提示与完整日志下载入口', async () => {
    vi.spyOn(tasksApi, 'logs').mockResolvedValue(chunk);
    const { container } = renderWithProviders(
      <TaskLogViewer taskId="task-loop" active={false} tail={10} />,
    );
    expect(await screen.findByText(/checkpoint saved step 3/)).toBeInTheDocument();
    expect(await screen.findByText('已截断，仅显示最近 10 行')).toBeInTheDocument();
    const download = screen.getByRole('link', { name: '下载完整日志' });
    expect(download).toHaveAttribute('href', '/api/v1/tasks/task-loop/logs/download');

    const logBox = screen.getByTestId('task-log-lines');
    expect(logBox.textContent).toContain('<script>alert("xss")</script>');
    expect(logBox.querySelector('script')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
  });

  it('用户上滚后暂停自动滚动并提示新增日志数量', async () => {
    vi.spyOn(tasksApi, 'logs').mockResolvedValue(chunk);
    const { queryClient } = renderWithProviders(
      <TaskLogViewer taskId="task-loop" active={false} tail={5000} />,
    );
    const logBox = await screen.findByTestId('task-log-lines');
    Object.defineProperty(logBox, 'scrollHeight', { configurable: true, value: 1000 });
    Object.defineProperty(logBox, 'clientHeight', { configurable: true, value: 400 });
    logBox.scrollTop = 0;
    fireEvent.scroll(logBox);

    await act(async () => {
      queryClient.setQueryData(queryKeys.tasks.logs('task-loop', 5000), {
        lines: [...chunk.lines, '新的一行日志'],
        truncated: false,
        cursor: '3',
      } satisfies TaskLogChunk);
    });

    expect(await screen.findByText('有 1 条新日志')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '有 1 条新日志' }));
    await waitFor(() => expect(screen.queryByText('有 1 条新日志')).not.toBeInTheDocument());
  });

  it('日志接口失败展示错误态', async () => {
    vi.spyOn(tasksApi, 'logs').mockRejectedValue(new ApiError('ValidationError', 'logs down', 400));
    renderWithProviders(<TaskLogViewer taskId="task-x" active={false} />);
    expect(await screen.findByText('日志加载失败')).toBeInTheDocument();
  });
});