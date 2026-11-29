import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { Task, TaskCreate } from '../src/api/types';
import { FALLBACK_TEMPLATES } from '../src/components/form/fallbackTemplates';
import { TaskWizard } from '../src/components/form/TaskWizard';
import { createTasks, createTemplates } from '../src/mocks/fixtures';
import { renderWithProviders } from './renderWithProviders';
import { employeeSession, platformAdminSession, seedSession } from './session';

const templates = [...createTemplates(), ...FALLBACK_TEMPLATES];
const sampleTask = createTasks()[0];
type SubmitFn = (payload: TaskCreate, idempotencyKey: string) => Promise<Task>;

function setup() {
  seedSession(employeeSession);
  const user = userEvent.setup();
  const onSubmit = vi.fn<SubmitFn>(async () => sampleTask);
  renderWithProviders(<TaskWizard templates={templates} submitting={false} onSubmit={onSubmit} />, {
    session: employeeSession,
  });
  return { user, onSubmit };
}

async function goToMcpStep(user: ReturnType<typeof userEvent.setup>): Promise<void> {
  fireEvent.change(screen.getByLabelText('任务标题'), { target: { value: 'MCP 工具步骤测试' } });
  await user.click(screen.getByText('代码开发'));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByText('代码开发 · 标准模板'));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByRole('button', { name: '填入示例' }));
  await user.click(screen.getByRole('button', { name: '下一步' }));
  await user.click(await screen.findByRole('button', { name: '下一步' }));
  expect(await screen.findByLabelText('我的连接器')).toBeInTheDocument();
  expect(screen.getByText('第 5 步，共 6 步')).toBeInTheDocument();
}

async function pickJenkinsTool(
  user: ReturnType<typeof userEvent.setup>,
): Promise<void> {
  fireEvent.mouseDown(screen.getByLabelText('我的连接器'));
  await user.click(await screen.findByTitle(/Jenkins/));
  fireEvent.mouseDown(screen.getByLabelText('工具'));
  await user.click(await screen.findByTitle(/ci\.get_log_tail/));
}

describe('任务提交向导「MCP 工具」步骤（E6a §1）', () => {
  it('仅展示白名单工具，添加调用后写入 params.mcp_tools 与 context_refs', async () => {
    const { user, onSubmit } = setup();
    await goToMcpStep(user);

    fireEvent.mouseDown(screen.getByLabelText('我的连接器'));
    await user.click(await screen.findByTitle(/Jenkins/));
    fireEvent.mouseDown(screen.getByLabelText('工具'));
    expect(await screen.findByTitle(/ci\.get_log_tail/)).toBeInTheDocument();
    expect(screen.queryByTitle(/ci\.trigger_build/)).not.toBeInTheDocument();
    await user.click(screen.getByTitle(/ci\.get_log_tail/));

    fireEvent.change(screen.getByLabelText('工具参数（JSON）'), {
      target: { value: '{"job":"nightly","lines":100}' },
    });
    await user.click(screen.getByRole('button', { name: '添加工具调用' }));
    expect(await screen.findByText('{"job":"nightly","lines":100}')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '移除' })).toBeInTheDocument();

    const refs = screen.getByLabelText('上下文引用');
    await user.click(refs);
    await user.type(refs, 'mcp://docs/spec-1{Enter}');

    await user.click(screen.getByRole('button', { name: '下一步' }));
    expect(await screen.findByText('截止时间与优先级')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '提交任务' }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const payload = onSubmit.mock.calls[0][0];
    expect(payload.params.mcp_tools).toEqual([
      {
        connector_id: 'A04',
        tool: 'ci.get_log_tail',
        args: { job: 'nightly', lines: 100 },
      },
    ]);
    expect(payload.params.context_refs).toEqual(['mcp://docs/spec-1']);
  });

  it('非法 args（数组）阻止添加并提示必须是 JSON 对象', async () => {
    const { user } = setup();
    await goToMcpStep(user);
    await pickJenkinsTool(user);

    fireEvent.change(screen.getByLabelText('工具参数（JSON）'), {
      target: { value: '[1,2,3]' },
    });
    await user.click(screen.getByRole('button', { name: '添加工具调用' }));

    expect(await screen.findByText('工具参数必须是 JSON 对象')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '移除' })).not.toBeInTheDocument();
  });

  it('未配置连接器时展示空态并可跳过该步骤', async () => {
    seedSession(platformAdminSession);
    const user = userEvent.setup();
    // 用平台管理员会话演示无配置空态（其 my-connectors 为空）。
    const onSubmit = vi.fn<SubmitFn>(async () => sampleTask);
    renderWithProviders(<TaskWizard templates={templates} submitting={false} onSubmit={onSubmit} />, {
      session: platformAdminSession,
    });
    fireEvent.change(screen.getByLabelText('任务标题'), { target: { value: '空态跳过' } });
    await user.click(screen.getByText('代码开发'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByText('代码开发 · 标准模板'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '填入示例' }));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '下一步' }));

    expect(await screen.findByText('尚未配置连接器')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: '去配置连接器' })).toHaveAttribute('href', '/mcp');
    await user.click(screen.getByRole('button', { name: '下一步' }));
    expect(await screen.findByText('截止时间与优先级')).toBeInTheDocument();
  });
});