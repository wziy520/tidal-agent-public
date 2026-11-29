import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { Task, TaskCreate } from '../src/api/types';
import { FALLBACK_TEMPLATES } from '../src/components/form/fallbackTemplates';
import { TaskWizard } from '../src/components/form/TaskWizard';
import { createTasks, createTemplates } from '../src/mocks/fixtures';
import { renderWithProviders } from './renderWithProviders';

const templates = [...createTemplates(), ...FALLBACK_TEMPLATES];
const sampleTask = createTasks()[0];
type SubmitFn = (payload: TaskCreate, idempotencyKey: string) => Promise<Task>;

function setup() {
  const user = userEvent.setup();
  const onSubmit = vi.fn<SubmitFn>(async () => sampleTask);
  renderWithProviders(<TaskWizard templates={templates} submitting={false} onSubmit={onSubmit} />);
  return { user, onSubmit };
}

async function goToDistribution(user: ReturnType<typeof userEvent.setup>): Promise<void> {
  fireEvent.change(screen.getByLabelText('任务标题'), { target: { value: '分发步骤测试' } });
  await user.click(screen.getByText('代码开发'));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByText('代码开发 · 标准模板'));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByRole('button', { name: '填入示例' }));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  expect(await screen.findByLabelText('分发方式')).toBeInTheDocument();
  expect(screen.getByText('第 4 步，共 6 步')).toBeInTheDocument();
}

async function pickKind(user: ReturnType<typeof userEvent.setup>, option: string): Promise<void> {
  // AntD 的 role=option 属于无障碍隐藏列表；可见选项带 title，需点击可见节点。
  fireEvent.mouseDown(screen.getByLabelText('分发方式'));
  await user.click(await screen.findByTitle(option));
}

describe('任务提交向导「结果分发」步骤', () => {
  it('git_push 必填 host 与 repo，缺少时停留第 4 步', async () => {
    const { user, onSubmit } = setup();
    await goToDistribution(user);
    await pickKind(user, 'Git 推送');
    expect(await screen.findByLabelText('分发主机')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: '下一步' }));

    expect(await screen.findByText('请填写分发主机')).toBeInTheDocument();
    expect(await screen.findByText('请填写目标仓库')).toBeInTheDocument();
    expect(screen.getByText('第 4 步，共 6 步')).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('提交载荷把 distribution 与 context_refs 写入 params', async () => {
    const { user, onSubmit } = setup();
    await goToDistribution(user);
    await pickKind(user, 'Git 推送');

    fireEvent.change(screen.getByLabelText('分发主机'), { target: { value: 'git.example.com' } });
    fireEvent.change(screen.getByLabelText('仓库'), { target: { value: 'team/svc' } });
    fireEvent.change(screen.getByLabelText('分支'), { target: { value: 'main' } });

    await user.click(screen.getByRole('button', { name: '下一步' }));
    // 上下文引用已移至第 5 步「MCP 工具」。
    const refs = await screen.findByLabelText('上下文引用');
    await user.click(refs);
    await user.type(refs, 'mcp://docs/spec-1{Enter}');

    await user.click(screen.getByRole('button', { name: '下一步' }));
    expect(await screen.findByText('截止时间与优先级')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '提交任务' }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(payload.params.distribution).toEqual([
      {
        kind: 'git_push',
        host: 'git.example.com',
        repo: 'team/svc',
        branch: 'main',
        create_mr: true,
        mr_title: null,
        path_prefix: null,
        webhook_url: null,
      },
    ]);
    expect(payload.params.context_refs).toEqual(['mcp://docs/spec-1']);
  });

  it('file_sync 前缀不能以 / 开头或包含 ..', async () => {
    const { user } = setup();
    await goToDistribution(user);
    await pickKind(user, '文件同步');

    fireEvent.change(screen.getByLabelText('文件前缀'), { target: { value: '../etc/passwd' } });
    await user.click(screen.getByRole('button', { name: '下一步' }));

    expect(
      await screen.findByText('前缀不能以 / 开头，且不能包含 ..'),
    ).toBeInTheDocument();
  });
});