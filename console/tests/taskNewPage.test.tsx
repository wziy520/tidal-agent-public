import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { employeeSession } from './session';
import { renderApp } from './renderWithProviders';

describe('新建任务页端到端（US-002）', () => {
  it('六步向导提交后跳转任务详情', async () => {
    const user = userEvent.setup();
    const { router } = renderApp({ initialEntries: ['/tasks/new'], session: employeeSession });

    await screen.findByRole('heading', { name: '新建任务' }, { timeout: 20000 });
    fireEvent.change(screen.getByLabelText('任务标题'), {
      target: { value: '端到端提交演示任务' },
    });
    await user.click(screen.getByText('代码开发'));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByText('代码开发 · 标准模板', undefined, { timeout: 20000 }));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    await user.click(await screen.findByRole('button', { name: '填入示例' }, { timeout: 20000 }));
    await user.click(screen.getByRole('button', { name: '下一步' }));
    // 第 4 步「结果分发」与第 5 步「MCP 工具」均可跳过。
    await user.click(await screen.findByRole('button', { name: '下一步' }, { timeout: 20000 }));
    await user.click(await screen.findByRole('button', { name: '下一步' }, { timeout: 20000 }));
    await user.click(await screen.findByRole('button', { name: '提交任务' }, { timeout: 20000 }));

    await waitFor(() => expect(router.state.location.pathname).toMatch(/^\/tasks\/[0-9a-f]{32}$/), {
      timeout: 15000,
    });
    expect(await screen.findByText('端到端提交演示任务', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(await screen.findByText('状态时间线', undefined, { timeout: 20000 })).toBeInTheDocument();
  }, 60_000);
});