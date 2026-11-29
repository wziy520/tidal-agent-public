import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { renderApp } from './renderWithProviders';
import { employeeSession } from './session';

function cardByTitle(title: string): HTMLElement {
  const heading = screen.getByText(title);
  const card = heading.closest('.ant-card');
  if (!card) throw new Error(`找不到卡片：${title}`);
  return card as HTMLElement;
}

async function renderMcpPage(): Promise<void> {
  renderApp({ initialEntries: ['/mcp'], session: employeeSession });
  await screen.findByRole('heading', { name: 'MCP 连接器' }, { timeout: 20000 });
}

function rowOf(scope: HTMLElement, text: string): HTMLElement {
  const cell = within(scope).getByText(text);
  const row = cell.closest('tr');
  if (!row) throw new Error(`找不到行：${text}`);
  return row as HTMLElement;
}

async function openEnableModal(user: ReturnType<typeof userEvent.setup>): Promise<HTMLElement> {
  const catalogCard = cardByTitle('连接器目录');
  const cell = await within(catalogCard).findByText('统一 GitLab（代码托管/MR/Pipeline）', undefined, {
    timeout: 20000,
  });
  const row = cell.closest('tr');
  if (!row) throw new Error('找不到连接器行');
  await user.click(within(row as HTMLElement).getByRole('button', { name: /^启用：/ }));
  return screen.findByRole('dialog');
}

describe('MCP 连接器自助配置页（E6a §1）', () => {
  it('渲染 41 个连接器目录并支持关键字筛选', async () => {
    await renderMcpPage();

    const catalogCard = cardByTitle('连接器目录');
    expect(
      await within(catalogCard).findByText('统一 GitLab（代码托管/MR/Pipeline）'),
    ).toBeInTheDocument();
    expect(within(catalogCard).getByText('Jenkins')).toBeInTheDocument();
    expect(within(catalogCard).getByText('4 个工具')).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('搜索连接器'), { target: { value: '自建 Wiki' } });
    await waitFor(() => {
      expect(within(catalogCard).getByText('自建 Wiki / 帮助中心')).toBeInTheDocument();
      expect(
        within(catalogCard).queryByText('统一 GitLab（代码托管/MR/Pipeline）'),
      ).not.toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText('搜索连接器'), { target: { value: 'git.get_file' } });
    await waitFor(() =>
      expect(
        within(catalogCard).getByText('部门自建 Git（Gitea/GitLab/裸 Git）'),
      ).toBeInTheDocument(),
    );
  });

  it('启用连接器：绑定本人凭据、勾选工具并保存到我的连接器', async () => {
    const user = userEvent.setup();
    await renderMcpPage();

    const dialog = await openEnableModal(user);
    expect(within(dialog).getByText('配置「统一 GitLab（代码托管/MR/Pipeline）」')).toBeInTheDocument();
    expect(within(dialog).getByText(/凭据由 vault 服务端代理注入/)).toBeInTheDocument();

    fireEvent.mouseDown(within(dialog).getByLabelText('绑定凭据'));
    const credentialOption = document.querySelector<HTMLElement>(
      '.ant-select-item-option[title="mcp.example.com · cred-mcp"]',
    );
    if (!credentialOption) throw new Error('找不到 MCP 凭据选项');
    await user.click(credentialOption);
    await user.click(within(dialog).getByRole('checkbox', { name: /git\.create_mr/ }));
    await user.click(within(dialog).getByRole('button', { name: '保存我的连接器' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument(), {
      timeout: 20000,
    });
    const myCard = cardByTitle('我的连接器');
    expect(
      await within(myCard).findByText('统一 GitLab（代码托管/MR/Pipeline）', undefined, {
        timeout: 20000,
      }),
    ).toBeInTheDocument();
    await waitFor(
      () => expect(within(myCard).getAllByText('mcp.example.com').length).toBeGreaterThanOrEqual(3),
      { timeout: 20000 },
    );
    expect(within(myCard).getByText('+1')).toBeInTheDocument();
  });

  it('编辑我的连接器：工具白名单更新后立即反映', async () => {
    const user = userEvent.setup();
    await renderMcpPage();

    const myCard = cardByTitle('我的连接器');
    await within(myCard).findByText('Jenkins');
    const row = rowOf(myCard, 'Jenkins');
    await user.click(within(row).getByRole('button', { name: '编辑' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('编辑「Jenkins」')).toBeInTheDocument();
    await user.click(within(dialog).getByRole('checkbox', { name: /ci\.trigger_build/ }));
    await user.click(within(dialog).getByRole('button', { name: '保存我的连接器' }));

    await waitFor(
      () => expect(within(myCard).getByText('ci.trigger_build')).toBeInTheDocument(),
      { timeout: 20000 },
    );
  });

  it('工具发现展示 tool_uid 钉住状态（已钉住/待审批）', async () => {
    const user = userEvent.setup();
    await renderMcpPage();

    const myCard = cardByTitle('我的连接器');
    await within(myCard).findByText('Jenkins');
    const row = rowOf(myCard, 'Jenkins');
    await user.click(within(row).getByRole('button', { name: '工具发现' }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('工具发现：Jenkins')).toBeInTheDocument();
    expect(await within(dialog).findByText('ci.get_log_tail')).toBeInTheDocument();
    expect(within(dialog).getByText('待审批')).toBeInTheDocument();
    expect(within(dialog).getAllByText('已钉住').length).toBeGreaterThan(0);
    expect(within(dialog).getAllByText(/^[0-9a-f]{16}…$/).length).toBeGreaterThan(0);
  });

  it('删除我的连接器需二次确认', async () => {
    const user = userEvent.setup();
    await renderMcpPage();

    const myCard = cardByTitle('我的连接器');
    await within(myCard).findByText('自建 Wiki / 帮助中心');
    const row = rowOf(myCard, '自建 Wiki / 帮助中心');
    await user.click(within(row).getByRole('button', { name: '删除' }));
    expect(await screen.findByText('确认删除该连接器配置？')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '确认' }));

    await waitFor(
      () => expect(within(myCard).queryByText('自建 Wiki / 帮助中心')).not.toBeInTheDocument(),
      { timeout: 20000 },
    );
  });
});