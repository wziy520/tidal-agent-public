import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from './renderWithProviders';
import { employeeSession, tenantAdminSession } from './session';

describe('showback 价值看板（Spec 15 §3）', () => {
  it('渲染采纳率、节省人时、任务数、质量均分与部门排行', async () => {
    renderApp({ initialEntries: ['/showback'], session: tenantAdminSession });

    expect(
      await screen.findByRole('heading', { name: '价值看板' }, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(await screen.findByTestId('kpi-adoption-rate', undefined, { timeout: 20000 })).toHaveTextContent(
      '72%',
    );
    expect(screen.getByTestId('kpi-time-saved')).toHaveTextContent('186.5');
    expect(screen.getByTestId('kpi-task-count')).toHaveTextContent('120');
    expect(screen.getByTestId('kpi-quality-avg')).toHaveTextContent('4.6');
    expect(screen.getByTestId('adoption-trend-chart')).toBeInTheDocument();
    expect(screen.getByText('平台研发部')).toBeInTheDocument();
    expect(screen.getByText('数据平台部')).toBeInTheDocument();
  });

  it('employee 访问价值看板显示 403', async () => {
    renderApp({ initialEntries: ['/showback'], session: employeeSession });
    expect(await screen.findByText('无访问权限')).toBeInTheDocument();
  });
});