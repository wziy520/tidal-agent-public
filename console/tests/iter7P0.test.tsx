import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import * as approvalsApi from '../src/api/approvals';
import * as subscriptionsApi from '../src/api/subscriptions';
import { TaskApprovals } from '../src/components/tasks/TaskApprovals';
import SubscriptionsPage from '../src/pages/SubscriptionsPage';
import { renderWithProviders } from './renderWithProviders';

vi.mock('../src/api/subscriptions', () => ({
  list: vi.fn(),
  presets: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
  trigger: vi.fn(),
}));

vi.mock('../src/api/approvals', () => ({
  list: vi.fn(),
  approve: vi.fn(),
  reject: vi.fn(),
}));

const subscription: subscriptionsApi.Subscription = {
  id: 'sub-1',
  tenant_id: 't1',
  owner_uid: 'u1',
  workflow_id: 'US-210',
  title: '文档站死链与术语一致性周巡检',
  task_type: 'review',
  cron: '0 22 * * 0',
  timezone: 'Asia/Shanghai',
  params: { rules: ['dead_link'] },
  enabled: true,
  next_run_at: '2026-11-29T14:00:00Z',
  last_run_at: null,
  last_task_id: null,
  last_error: null,
  run_count: 0,
  failure_count: 0,
  created_at: '2026-11-24T00:00:00Z',
  updated_at: '2026-11-24T00:00:00Z',
};

const preset: subscriptionsApi.SubscriptionPreset = {
  story_id: 'US-210',
  workflow_id: 'US-210',
  title: subscription.title,
  task_type: 'review',
  cron: '0 22 * * 0',
  timezone: 'Asia/Shanghai',
  cadence: 'weekly',
  default_params: { rules: ['dead_link'] },
};

describe('迭代7 P0：周期订阅 UI', () => {
  it('列出订阅并可立即触发', async () => {
    vi.mocked(subscriptionsApi.list).mockResolvedValue([subscription]);
    vi.mocked(subscriptionsApi.presets).mockResolvedValue([preset]);
    vi.mocked(subscriptionsApi.trigger).mockResolvedValue({
      subscription_id: 'sub-1',
      task_id: 'task-9',
    });
    renderWithProviders(<SubscriptionsPage />);

    expect(await screen.findByText(subscription.title)).toBeInTheDocument();
    expect(screen.getByText('0 22 * * 0')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '立即触发' }));
    await waitFor(() =>
      expect(vi.mocked(subscriptionsApi.trigger).mock.calls[0]?.[0]).toBe('sub-1'),
    );
  });

  it('选择预设自动填充工作流与 cron', async () => {
    vi.mocked(subscriptionsApi.list).mockResolvedValue([]);
    vi.mocked(subscriptionsApi.presets).mockResolvedValue([preset]);
    const user = userEvent.setup();
    renderWithProviders(<SubscriptionsPage />);

    await user.click(await screen.findByRole('button', { name: '新建订阅' }));
    expect(await screen.findByText('周期故事预设')).toBeInTheDocument();

    await user.click(screen.getByRole('combobox', { name: '周期故事预设' }));
    await user.click(
      await screen.findByText('US-210 · 文档站死链与术语一致性周巡检 (weekly)'),
    );

    expect(screen.getByLabelText('工作流 ID')).toHaveValue('US-210');
    expect(screen.getByLabelText('cron 表达式')).toHaveValue('0 22 * * 0');
  });
});

describe('迭代7 P0：审批门签署 UI', () => {
  it('审批人可直接签署并刷新', async () => {
    const record: approvalsApi.TaskApproval = {
      approval_id: 'ap-1',
      task_id: 'task-1',
      action: 'release',
      args_hash: 'abc',
      policy: 'four_eyes',
      note: 'L4 涉密产物双人审批',
      required: 2,
      state: 'pending',
      approvers: ['sec1', 'owner2'],
      approved_by: [],
      signed_by_me: false,
      can_sign: true,
      expires_at: '2026-11-24T12:00:00Z',
      created_at: '2026-11-24T09:00:00Z',
    };
    vi.mocked(approvalsApi.list).mockResolvedValue([record]);
    vi.mocked(approvalsApi.approve).mockResolvedValue({
      ...record,
      approved_by: ['sec1'],
      signed_by_me: true,
      can_sign: false,
    });
    const user = userEvent.setup();
    renderWithProviders(<TaskApprovals taskId="task-1" />);

    expect(await screen.findByTestId('task-approvals')).toBeInTheDocument();
    expect(screen.getByText('已签 0/2')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '签署' }));
    await waitFor(() =>
      expect(approvalsApi.approve).toHaveBeenCalledWith('task-1', 'ap-1'),
    );
  });
});