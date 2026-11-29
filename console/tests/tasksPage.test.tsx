import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import * as tasksApi from '../src/api/tasks';
import type { Page, Task } from '../src/api/types';
import { TaskTable } from '../src/components/tasks/TaskTable';
import { createTasks } from '../src/mocks/fixtures';
import { employeeSession } from './session';
import { renderApp, renderWithProviders } from './renderWithProviders';

function pageOf(items: Task[], page = 1, limit = 20, total = items.length): Page<Task> {
  return { items, meta: { total, page, limit } };
}

describe('任务列表筛选/分页/URL 同步（TC-07）', () => {
  it('从 URL 解析筛选、分页并传给 API', async () => {
    const spy = vi.spyOn(tasksApi, 'list').mockResolvedValue(pageOf([createTasks()[0]]));
    renderApp({
      initialEntries: ['/tasks?state=RUNNING&task_type=code_dev&page=2&pageSize=10'],
      session: employeeSession,
    });
    expect(await screen.findByText('夜间批量补全单元测试（演示抢占恢复）', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(spy).toHaveBeenCalledWith(
      expect.objectContaining({ state: 'RUNNING', task_type: 'code_dev', page: 2, limit: 10 }),
    );
  });

  it('非法 state 被忽略，不产生错误请求', async () => {
    const spy = vi.spyOn(tasksApi, 'list').mockResolvedValue(pageOf([]));
    renderApp({
      initialEntries: ['/tasks?state=NOT_A_STATE'],
      session: employeeSession,
    });
    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(spy.mock.calls[0][0].state).toBeUndefined();
  });

  it('修改关键字筛选写入 query string 并回到第一页', async () => {
    const user = userEvent.setup();
    vi.spyOn(tasksApi, 'list').mockResolvedValue(pageOf([createTasks()[0]], 2, 10));
    const { router } = renderApp({
      initialEntries: ['/tasks?page=2&pageSize=10'],
      session: employeeSession,
    });
    await screen.findByText('夜间批量补全单元测试（演示抢占恢复）', undefined, { timeout: 20000 });
    const input = screen.getByPlaceholderText('按标题搜索');
    await user.type(input, '周报');
    await waitFor(() => {
      expect(router.state.location.search).toContain('q=%E5%91%A8%E6%8A%A5');
      expect(router.state.location.search).toContain('page=1');
    });
  });

  it('空列表展示清空筛选入口并清除 URL 条件', async () => {
    const user = userEvent.setup();
    vi.spyOn(tasksApi, 'list').mockResolvedValue(pageOf([]));
    const { router } = renderApp({
      initialEntries: ['/tasks?state=QUEUED'],
      session: employeeSession,
    });
    await user.click(await screen.findByRole('button', { name: '清空筛选' }, { timeout: 20000 }));
    await waitFor(() => {
      expect(router.state.location.search).not.toContain('state=');
      expect(router.state.location.search).toContain('page=1');
    });
  });

  it('TaskTable 翻页回调携带页码与页大小，取消按钮仅在可取消状态出现', async () => {
    const user = userEvent.setup();
    const onPageChange = vi.fn();
    const onRowClick = vi.fn();
    const onCancel = vi.fn();
    const tasks = createTasks();
    const queued = tasks.find((task) => task.state === 'QUEUED');
    const succeeded = tasks.find((task) => task.state === 'SUCCEEDED');
    if (!queued || !succeeded) throw new Error('fixtures 缺少测试任务');

    renderWithProviders(
      <TaskTable
        tasks={[queued, succeeded]}
        meta={{ total: 45, page: 1, limit: 10 }}
        page={1}
        pageSize={10}
        onPageChange={onPageChange}
        onRowClick={onRowClick}
        onCancel={onCancel}
      />,
    );

    await user.click(screen.getByTitle('2'));
    expect(onPageChange).toHaveBeenCalledWith(2, 10);

    expect(screen.getAllByRole('button', { name: '取消' })).toHaveLength(1);
    await user.click(screen.getAllByRole('button', { name: '详情' })[0]);
    expect(onRowClick).toHaveBeenCalledWith(queued);
  });

  it('列表加载失败展示错误与重试入口', async () => {
    vi.spyOn(tasksApi, 'list').mockRejectedValue(new Error('boom'));
    renderApp({ initialEntries: ['/tasks'], session: employeeSession });
    expect(await screen.findByText('任务列表加载失败', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重试' })).toBeInTheDocument();
  });
});