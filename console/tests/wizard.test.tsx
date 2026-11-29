import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../src/api/client';
import type { Task, TaskCreate } from '../src/api/types';
import { FALLBACK_TEMPLATES } from '../src/components/form/fallbackTemplates';
import { TaskWizard } from '../src/components/form/TaskWizard';
import { createTasks, createTemplates } from '../src/mocks/fixtures';
import { renderWithProviders } from './renderWithProviders';

const templates = [...createTemplates(), ...FALLBACK_TEMPLATES];
const sampleTask = createTasks()[0];

type SubmitFn = (payload: TaskCreate, idempotencyKey: string) => Promise<Task>;

function setup(onSubmit?: SubmitFn) {
  const user = userEvent.setup();
  const spy = vi.fn<SubmitFn>(onSubmit ?? (async () => sampleTask));
  renderWithProviders(
    <TaskWizard templates={templates} submitting={false} onSubmit={spy} />,
  );
  return { user, onSubmit: spy };
}

async function fillToSchedule(user: ReturnType<typeof userEvent.setup>): Promise<void> {
  fireEvent.change(screen.getByLabelText('任务标题'), { target: { value: '夜间批量补全单元测试' } });
  await user.click(screen.getByText('代码开发'));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByText('代码开发 · 标准模板'));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByRole('button', { name: '填入示例' }));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByRole('button', { name: '下一步' }));
  // 第 5 步「MCP 工具」可跳过，直接进入截止时间步骤。
  await user.click(await screen.findByRole('button', { name: '下一步' }));
  expect(await screen.findByText('截止时间与优先级')).toBeInTheDocument();
}

describe('任务向导分步校验与幂等键（TC-08/TC-10）', () => {
  it('标题为空时阻止进入下一步并停留第 1 步', async () => {
    const { user } = setup();
    await user.click(screen.getByRole('button', { name: '下一步' }));
    expect(await screen.findByText('请输入任务标题')).toBeInTheDocument();
    expect(screen.getByText('第 1 步，共 6 步')).toBeInTheDocument();
    expect(screen.getByText('请选择任务类型')).toBeInTheDocument();
  });

  it('完成四步后提交一次且头/体幂等键一致', async () => {
    const { user, onSubmit } = setup();
    await fillToSchedule(user);
    await user.click(screen.getByRole('button', { name: '提交任务' }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const [payload, key] = onSubmit.mock.calls[0];
    expect(payload.title).toBe('夜间批量补全单元测试');
    expect(payload.task_type).toBe('code_dev');
    expect(payload.template_id).toBe('tpl-code-dev');
    expect(payload.params).toMatchObject({ repo_url: 'https://git.example.com/team/svc' });
    expect('idempotency_key' in payload).toBe(false);
    expect(key).toMatch(/^[0-9a-f-]{36}$/);
  });

  it('合法输入只生成一个幂等键，成功后轮换', async () => {
    const { user, onSubmit } = setup();
    await fillToSchedule(user);
    await user.click(screen.getByRole('button', { name: '提交任务' }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    await user.click(screen.getByRole('button', { name: '提交任务' }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2));
    const firstKey = onSubmit.mock.calls[0][1];
    const secondKey = onSubmit.mock.calls[1][1];
    expect(firstKey).not.toBe(secondKey);
  });

  it('截止时间早于现在 5 分钟被拒绝', async () => {
    const { user, onSubmit } = setup();
    await fillToSchedule(user);
    const deadline = screen.getByPlaceholderText('选择截止时间');
    const today = new Date();
    const pad = (value: number): string => String(value).padStart(2, '0');
    const todayAtMidnight = `${today.getFullYear()}-${pad(today.getMonth() + 1)}-${pad(today.getDate())} 00:00`;
    await user.click(deadline);
    await user.clear(deadline);
    await user.type(deadline, todayAtMidnight);
    await user.keyboard('{Enter}');
    await user.click(screen.getByRole('button', { name: '提交任务' }));
    expect(await screen.findByText('截止时间需晚于当前时间 5 分钟', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('409 幂等冲突展示既有任务入口且不重复创建', async () => {
    const { user, onSubmit } = setup(async () => {
      throw new ApiError('IDEMPOTENCY_CONFLICT', '相同任务已存在', 409, undefined, [
        { task_id: 'task-existing' },
      ]);
    });
    await fillToSchedule(user);
    await user.click(screen.getByRole('button', { name: '提交任务' }));
    expect(await screen.findByText('相同任务已存在')).toBeInTheDocument();
    const link = screen.getByRole('link', { name: '查看既有任务' });
    expect(link).toHaveAttribute('href', '/tasks/task-existing');
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it('429 配额不足保留表单并提示', async () => {
    const { user } = setup(async () => {
      throw new ApiError('QUOTA_EXCEEDED', '配额不足', 429);
    });
    await fillToSchedule(user);
    await user.click(screen.getByRole('button', { name: '提交任务' }));
    expect(await screen.findByText('当前配额已用尽，表单内容已保留；请稍后重试或联系管理员。')).toBeInTheDocument();
    expect(screen.getByText('第 6 步，共 6 步')).toBeInTheDocument();
  });

  it('切换任务类型会清空不匹配的模板选择', async () => {
    const { user } = setup();
    fireEvent.change(screen.getByLabelText('任务标题'), { target: { value: '类型切换测试' } });
    await user.click(screen.getByText('代码开发'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByText('代码开发 · 标准模板'));
    await user.click(screen.getByRole('button', { name: '上一步' }));
    await user.click(screen.getByText('文档处理'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    expect(await screen.findByText('文档结构化（零代码）')).toBeInTheDocument();
    expect(screen.queryByText('代码开发 · 标准模板')).not.toBeInTheDocument();
  });
});