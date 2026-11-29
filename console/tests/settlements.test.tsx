import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import type { SettlementEvent } from '../src/api/types';
import { createSettlementEvents, createSettlements } from '../src/mocks/fixtures';
import { SettlementTimeline } from '../src/components/settlements/SettlementTimeline';
import { renderApp, renderWithProviders } from './renderWithProviders';
import { employeeSession, platformAdminSession, tenantAdminSession } from './session';

describe('结算中心（D-016 / Q-014）', () => {
  it('tenant-admin 只看到确认/争议按钮，看不到结算与生成', async () => {
    renderApp({ initialEntries: ['/settlements'], session: tenantAdminSession });

    expect(await screen.findByRole('button', { name: '确认' }, { timeout: 20000 })).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: '标记争议' }).length).toBeGreaterThan(0);
    expect(screen.queryByRole('button', { name: '结算' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '生成结算单' })).not.toBeInTheDocument();
  });

  it('platform-admin 只看到结算/生成按钮，看不到确认', async () => {
    renderApp({ initialEntries: ['/settlements'], session: platformAdminSession });

    expect(await screen.findByRole('button', { name: '结算' }, { timeout: 20000 })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '生成结算单' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '确认' })).not.toBeInTheDocument();
  });

  it('employee 访问结算页显示 403 而非登录页', async () => {
    renderApp({ initialEntries: ['/settlements'], session: employeeSession });

    expect(await screen.findByText('无访问权限')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: '登录' })).not.toBeInTheDocument();
  });

  it('platform-admin 可打开 BU 分摊视图（AUD-30）', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/settlements'], session: platformAdminSession });

    await user.click(
      await screen.findByRole('button', { name: 'BU 分摊' }, { timeout: 20000 }),
    );
    expect(
      await screen.findByText('数据平台部', undefined, { timeout: 20000 }),
    ).toBeInTheDocument();
    const amounts = await screen.findAllByText('¥1,280.00');
    expect(amounts.length).toBeGreaterThan(0);
  });

  it('tenant-admin 确认待确认结算单后行内状态变为已确认', async () => {
    const user = userEvent.setup();
    const pending = createSettlements().find(
      (record) => record.tenant_id === 't-team-data' && record.state === 'pending',
    );
    if (!pending) throw new Error('fixture 缺少待确认结算单');
    renderApp({ initialEntries: ['/settlements'], session: tenantAdminSession });

    const periodCell = await screen.findByText(pending.period, undefined, { timeout: 20000 });
    const row = periodCell.closest('tr');
    if (!row) throw new Error('找不到结算单行');
    await user.click(within(row).getByRole('button', { name: '确认' }));

    await waitFor(
      () => {
        expect(within(row).getByText('已确认')).toBeInTheDocument();
      },
      { timeout: 20000 },
    );
  });

  it('platform-admin 结算已确认结算单后状态变为已结算', async () => {
    const user = userEvent.setup();
    const confirmed = createSettlements().find(
      (record) => record.tenant_id === 't-team-data' && record.state === 'confirmed',
    );
    if (!confirmed) throw new Error('fixture 缺少已确认结算单');
    renderApp({ initialEntries: ['/settlements'], session: platformAdminSession });

    const periodCell = await screen.findByText(confirmed.period, undefined, { timeout: 20000 });
    const row = periodCell.closest('tr');
    if (!row) throw new Error('找不到结算单行');
    await user.click(within(row).getByRole('button', { name: '结算' }));

    await waitFor(
      () => {
        expect(within(row).getByText('已结算')).toBeInTheDocument();
      },
      { timeout: 20000 },
    );
  });

  it('tenant-admin 标记争议后状态变为有争议', async () => {
    const user = userEvent.setup();
    const pending = createSettlements().find(
      (record) => record.tenant_id === 't-team-data' && record.state === 'pending',
    );
    if (!pending) throw new Error('fixture 缺少待确认结算单');
    renderApp({ initialEntries: ['/settlements'], session: tenantAdminSession });

    const periodCell = await screen.findByText(pending.period, undefined, { timeout: 20000 });
    const row = periodCell.closest('tr');
    if (!row) throw new Error('找不到结算单行');
    await user.click(within(row).getByRole('button', { name: '标记争议' }));

    await waitFor(
      () => {
        expect(within(row).getByText('有争议')).toBeInTheDocument();
      },
      { timeout: 20000 },
    );
  });

  it('platform-admin 生成结算单后列表新增一行', async () => {
    const user = userEvent.setup();
    const before = createSettlements();
    const nextPeriod = before[0].period;
    const targetTenantId = 't-team-fin';
    const beforeCount = before.filter(
      (record) => record.period === nextPeriod && record.tenant_id === targetTenantId,
    ).length;
    renderApp({ initialEntries: ['/settlements'], session: platformAdminSession });

    await screen.findByRole('button', { name: '生成结算单' }, { timeout: 20000 });
    expect(
      screen.queryAllByText(nextPeriod).filter((node) => node.closest('tr') !== null),
    ).toHaveLength(beforeCount);
    await user.click(screen.getByRole('button', { name: '生成结算单' }));

    await waitFor(
      () => {
        const rows = screen.queryAllByText(nextPeriod).filter((node) => node.closest('tr') !== null);
        expect(rows.length).toBeGreaterThan(beforeCount);
      },
      { timeout: 20000 },
    );
  });

  it('状态登记时间线渲染 from → to、操作人与时间', () => {
    const events: SettlementEvent[] = createSettlementEvents().filter(
      (event) => event.settlement_id === 'stl-confirmed',
    );
    renderWithProviders(<SettlementTimeline events={events} />);
    expect(screen.getByText('待确认 → 已确认')).toBeInTheDocument();
    expect(screen.getByText(/u-tenant-admin/)).toBeInTheDocument();
  });
});