import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { Task, TaskCreate } from '../src/api/types';
import { TaskWizard } from '../src/components/form/TaskWizard';
import { createTasks, createTemplates } from '../src/mocks/fixtures';
import { renderWithProviders } from './renderWithProviders';
import { employeeSession, seedSession } from './session';

const templates = createTemplates();
const sampleTask = createTasks()[0];

type SubmitFn = (payload: TaskCreate, idempotencyKey: string) => Promise<Task>;

function setup() {
  const user = userEvent.setup();
  const spy = vi.fn<SubmitFn>(async () => sampleTask);
  seedSession(employeeSession);
  renderWithProviders(
    <TaskWizard templates={templates} submitting={false} onSubmit={spy} />,
    { session: employeeSession },
  );
  return { user, onSubmit: spy };
}

async function pickWorkflow(
  user: ReturnType<typeof userEvent.setup>,
  label: RegExp,
): Promise<void> {
  await user.click(screen.getByText('工作流目录（135）'));
  // Wait for the catalogue request to settle before opening the dropdown.
  await waitFor(
    () => expect(screen.queryByText('正在加载工作流目录…')).not.toBeInTheDocument(),
    { timeout: 5000 },
  );
  const combos = screen.getAllByRole('combobox');
  fireEvent.mouseDown(combos[0]);
  const options = await screen.findAllByText(label);
  await user.click(options[options.length - 1]);
}

describe('工作流目录提交（Spec 13 §7 / P0-1）', () => {
  it('选择工作流后提交 workflow_id + 参数，而不是模板', async () => {
    const { user, onSubmit } = setup();
    fireEvent.change(screen.getByLabelText('任务标题'), {
      target: { value: '夜间模型评测' },
    });
    await user.click(screen.getByText('代码评测'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await pickWorkflow(user, /US-401/);
    await user.type(
      screen.getByPlaceholderText('审核人 uid'),
      'reviewer-1',
    );
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '填入示例' }));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '提交任务' }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const [payload] = onSubmit.mock.calls[0];
    expect(payload.workflow_id).toBe('US-401');
    expect(payload.template_id).toBeUndefined();
    expect(payload.task_type).toBe('code_eval');
    expect(payload.reviewer_uid).toBe('reviewer-1');
    expect(payload.params.candidate_refs).toBeDefined();
  });

  it('工作流模式未选择时阻止进入下一步', async () => {
    const { user, onSubmit } = setup();
    fireEvent.change(screen.getByLabelText('任务标题'), {
      target: { value: '未选择工作流' },
    });
    await user.click(screen.getByText('数据处理'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(screen.getByText('工作流目录（135）'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    expect(await screen.findByText('请选择要提交的工作流')).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('模板模式仍按 template_id 提交（向后兼容）', async () => {
    const { user, onSubmit } = setup();
    fireEvent.change(screen.getByLabelText('任务标题'), {
      target: { value: '模板模式' },
    });
    await user.click(screen.getByText('代码开发'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByText('代码开发 · 标准模板'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '填入示例' }));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '提交任务' }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const [payload] = onSubmit.mock.calls[0];
    expect(payload.template_id).toBe('tpl-code-dev');
    expect(payload.workflow_id).toBeUndefined();
  });
});