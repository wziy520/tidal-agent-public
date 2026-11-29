import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { DistributionRecord } from '../src/api/types';
import { DistributionPanel } from '../src/components/distributions/DistributionPanel';
import { DistributionTimeline } from '../src/components/distributions/DistributionTimeline';
import { createDistributionRecords } from '../src/mocks/fixtures';
import { renderWithProviders } from './renderWithProviders';
import { employeeSession, seedSession } from './session';

const taskRecords = (): DistributionRecord[] =>
  createDistributionRecords().filter((record) => record.task_id === 'task-loop');

describe('任务详情分发面板（N-001）', () => {
  it('渲染全部分发状态徽标与目标描述', () => {
    renderWithProviders(<DistributionTimeline records={taskRecords()} />);

    expect(screen.getByText('待分发')).toBeInTheDocument();
    expect(screen.getByText('分发中')).toBeInTheDocument();
    expect(screen.getByText('已送达')).toBeInTheDocument();
    expect(screen.getByText('分发失败')).toBeInTheDocument();
    expect(screen.getByText('冲突（已建 MR）')).toBeInTheDocument();
    expect(screen.getAllByText(/team\/payments/).length).toBeGreaterThan(0);
    expect(screen.getByText(/users\/u-employee/)).toBeInTheDocument();
    expect(screen.getByText(/webhook\.example\.com/)).toBeInTheDocument();
  });

  it('result_ref 渲染为可点击链接，冲突记录给出 MR 回退说明', () => {
    renderWithProviders(<DistributionTimeline records={taskRecords()} />);

    const mrLink = screen.getByRole('link', {
      name: 'https://git.example.com/team/payments/merge_requests/42',
    });
    expect(mrLink).toHaveAttribute(
      'href',
      'https://git.example.com/team/payments/merge_requests/42',
    );
    expect(screen.getByText('目标分支已前进（非快进），已自动创建合并请求，请人工处理。')).toBeInTheDocument();
  });

  it('commit SHA 拼接为仓库提交链接', () => {
    const base = taskRecords()[0];
    const commitRecord: DistributionRecord = {
      ...base,
      id: 'rec-commit',
      state: 'delivered',
      result_ref: 'c0ffee1234567890',
      target: { ...base.target, kind: 'git_push', host: 'git.example.com', repo: 'team/payments' },
    };
    renderWithProviders(<DistributionTimeline records={[commitRecord]} />);

    const link = screen.getByRole('link', { name: 'c0ffee1234567890' });
    expect(link).toHaveAttribute(
      'href',
      'https://git.example.com/team/payments/commit/c0ffee1234567890',
    );
  });

  it('仅失败记录展示重试按钮，点击回调携带记录', async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const records = taskRecords();
    renderWithProviders(<DistributionTimeline records={records} onRetry={onRetry} />);

    const retryButtons = screen.getAllByRole('button', { name: '重试' });
    expect(retryButtons).toHaveLength(1);
    await user.click(retryButtons[0]);

    const failed = records.find((record) => record.state === 'failed');
    expect(onRetry).toHaveBeenCalledWith(failed);
  });

  it('面板从任务分发端点加载并重试成功刷新状态', async () => {
    const user = userEvent.setup();
    seedSession(employeeSession);
    renderWithProviders(<DistributionPanel taskId="task-loop" />, { session: employeeSession });

    expect(await screen.findByText('结果分发', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(
      await screen.findByRole(
        'link',
        { name: 'https://git.example.com/team/payments/merge_requests/42' },
        { timeout: 20000 },
      ),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '重试' }));
    await waitFor(
      () => {
        expect(screen.getAllByText('已送达')).toHaveLength(2);
      },
      { timeout: 20000 },
    );
  });
});