import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { platformAdminSession, tenantAdminSession } from './session';
import { renderApp } from './renderWithProviders';

describe('管理页租户配额编辑', () => {
  it('platform-admin 修改配额后表格刷新', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/admin/tenants'], session: platformAdminSession });
    const editButtons = await screen.findAllByRole('button', { name: '编辑配额' }, { timeout: 20000 });
    await user.click(editButtons[0]);

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('编辑配额：员工个人租户')).toBeInTheDocument();
    const maxConcurrent = within(dialog).getByLabelText('最大并发');
    fireEvent.change(maxConcurrent, { target: { value: '30' } });
    await user.click(within(dialog).getByRole('button', { name: '保存' }));

    await waitFor(
      () => {
        expect(screen.getByText(/并发 30/)).toBeInTheDocument();
      },
      { timeout: 20000 },
    );
  });

  it('tenant-admin 打开编辑按钮为禁用，不发起写操作', async () => {
    renderApp({ initialEntries: ['/admin/tenants'], session: tenantAdminSession });
    const editButtons = await screen.findAllByRole('button', { name: '编辑配额' }, { timeout: 20000 });
    expect(editButtons.every((button) => button.hasAttribute('disabled'))).toBe(true);
  });
});