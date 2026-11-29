import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import type { SessionUser } from '../src/api/types';
import { createIsolationAudits } from '../src/mocks/schedulingFixtures';
import IsolationAuditPage from '../src/pages/IsolationAuditPage';
import { auditorSession, employeeSession, platformAdminSession, seedSession } from './session';
import { renderApp, renderWithProviders } from './renderWithProviders';

const violationCount = createIsolationAudits().filter((row) => !row.owner_bind_verified).length;

function renderIsolation(session: SessionUser) {
  seedSession(session);
  renderWithProviders(<IsolationAuditPage />, { session });
}

describe('分发隔离审计视图（E7b）', () => {
  it('employee 无权访问隔离审计', async () => {
    renderApp({ initialEntries: ['/admin/isolation'], session: employeeSession });
    expect(await screen.findByText('无访问权限')).toBeInTheDocument();
  });

  it('platform-admin 看到审计表格，绑定失败行高亮并告警', { timeout: 240_000 }, async () => {
    renderIsolation(platformAdminSession);
    expect(
      await screen.findByRole('heading', { name: '分发隔离审计' }, { timeout: 60000 }),
    ).toBeInTheDocument();
    const alert = await screen.findByTestId('isolation-violation-alert', undefined, {
      timeout: 60000,
    });
    expect(alert).toHaveTextContent(`检测到 ${violationCount} 条 owner 绑定校验失败`);
    expect(document.querySelectorAll('.isolation-row--violation')).toHaveLength(violationCount);
    expect(screen.getAllByText('git.example.com').length).toBeGreaterThan(0);
  });

  it('按结果筛选只展示绑定失败记录', { timeout: 240_000 }, async () => {
    const user = userEvent.setup();
    renderIsolation(platformAdminSession);
    await screen.findByTestId('isolation-violation-alert', undefined, { timeout: 60000 });

    fireEvent.mouseDown(screen.getByRole('combobox', { name: '结果筛选' }));
    await waitFor(() => {
      expect(document.querySelector('.ant-select-item-option[title="分发失败"]')).not.toBeNull();
    });
    await user.click(document.querySelector('.ant-select-item-option[title="分发失败"]') as Element);

    await waitFor(
      () => {
        const rows = document.querySelectorAll('tr[data-row-key]');
        expect(rows.length).toBeGreaterThan(0);
        expect(document.querySelectorAll('.isolation-row--violation')).toHaveLength(rows.length);
      },
      { timeout: 60000 },
    );
    const table = screen.getByTestId('isolation-audit');
    expect(within(table).queryByText('已送达')).not.toBeInTheDocument();
  });

  it('auditor 可只读访问隔离审计', { timeout: 240_000 }, async () => {
    renderIsolation(auditorSession);
    expect(
      await screen.findByRole('heading', { name: '分发隔离审计' }, { timeout: 60000 }),
    ).toBeInTheDocument();
    expect(await screen.findByTestId('isolation-violation-alert', undefined, { timeout: 60000 })).toBeInTheDocument();
  });
});