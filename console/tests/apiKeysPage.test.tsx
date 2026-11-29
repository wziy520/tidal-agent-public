import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { renderApp } from './renderWithProviders';
import { employeeSession } from './session';

async function renderApiKeysPage(): Promise<void> {
  renderApp({ initialEntries: ['/settings/api-keys'], session: employeeSession });
  await screen.findByRole('heading', { name: 'API 令牌（PAT）' }, { timeout: 20000 });
  await screen.findByText('nightly-ci', undefined, { timeout: 20000 });
}

function rowOf(text: string): HTMLElement {
  const cell = screen.getByText(text);
  const row = cell.closest('tr');
  if (!row) throw new Error(`找不到 PAT 行：${text}`);
  return row as HTMLElement;
}

describe('PAT 个人访问令牌管理页（E6a §2）', () => {
  it('列表仅展示元数据与状态，不出现明文/哈希', async () => {
    await renderApiKeysPage();

    expect(screen.getByText('nightly-ci')).toBeInTheDocument();
    expect(screen.getByText('old-script')).toBeInTheDocument();
    expect(screen.getByText('已过期')).toBeInTheDocument();
    expect(screen.getAllByText('生效中').length).toBeGreaterThan(0);
    expect(screen.queryByText(/pat_u-employee_/)).not.toBeInTheDocument();
    expect(screen.queryByText(/token_hash\s*[:=]/i)).not.toBeInTheDocument();
    expect(screen.queryByText('platform-automation')).not.toBeInTheDocument();
  });

  it('创建 PAT 后明文仅显示一次，可复制，关闭后从 DOM 消失', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText },
    });
    await renderApiKeysPage();

    fireEvent.change(screen.getByLabelText('名称'), { target: { value: 'cursor-ide' } });
    await user.click(screen.getByRole('button', { name: '创建 PAT' }));

    expect(
      await screen.findByText('PAT 已创建（明文仅显示一次）', undefined, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(
      screen.getByText('这是唯一一次显示明文。关闭后无法再次查看；若丢失请吊销后重新创建。'),
    ).toBeInTheDocument();
    const secret = screen.getByTestId('pat-secret');
    const token = secret.textContent ?? '';
    expect(token).toMatch(/^pat_u-employee_[0-9a-f]{32}$/);

    await user.click(screen.getByRole('button', { name: /复制令牌/ }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(token));

    const closeButtons = screen.getAllByRole('button', { name: '关闭' });
    await user.click(closeButtons[closeButtons.length - 1]);
    await waitFor(() => expect(screen.queryByTestId('pat-secret')).not.toBeInTheDocument());
    expect(screen.queryByText(token)).not.toBeInTheDocument();
    expect(await screen.findByText('cursor-ide')).toBeInTheDocument();
  });

  it('吊销需二次确认，吊销后状态即时失效', async () => {
    const user = userEvent.setup();
    await renderApiKeysPage();

    const row = rowOf('nightly-ci');
    await user.click(within(row).getByRole('button', { name: '吊销' }));
    expect(await screen.findByText('确认吊销该 PAT？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '确认' }));

    await waitFor(
      () => {
        const fresh = rowOf('nightly-ci');
        expect(within(fresh).getByText('已吊销')).toBeInTheDocument();
      },
      { timeout: 20000 },
    );
  });

  it('名称为空时阻止创建并给出校验提示', async () => {
    const user = userEvent.setup();
    await renderApiKeysPage();

    await user.click(screen.getByRole('button', { name: '创建 PAT' }));

    expect(await screen.findByText('请输入令牌名称')).toBeInTheDocument();
    expect(screen.queryByTestId('pat-secret')).not.toBeInTheDocument();
  });
});