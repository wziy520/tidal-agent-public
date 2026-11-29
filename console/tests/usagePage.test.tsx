import { screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import {
  createHeadroom,
  createQuota,
  createQueueSummary,
  createUsageDaily,
  createWindowState,
} from '../src/mocks/fixtures';
import { server } from '../src/mocks/server';
import { formatNumber } from '../src/utils/format';
import { renderApp } from './renderWithProviders';
import { employeeSession } from './session';

function statusPayload(quota = createQuota()) {
  return {
    window: createWindowState(),
    headroom: createHeadroom(),
    summary: createQueueSummary(),
    quota,
  };
}

describe('用量与计划页（tokens_in/out + 预算）', () => {
  it('展示输入/输出 tokens、CPU·h、任务数、趋势与每日明细', async () => {
    const rows = createUsageDaily(7);
    const expectedIn = rows.reduce((sum, row) => sum + row.tokens_in, 0);
    const expectedOut = rows.reduce((sum, row) => sum + row.tokens_out, 0);
    renderApp({ initialEntries: ['/usage'], session: employeeSession });

    const tokensIn = await screen.findByTestId('usage-kpi-tokens-in', undefined, {
      timeout: 20000,
    });
    expect(tokensIn).toHaveTextContent(formatNumber(expectedIn));
    const tokensOut = await screen.findByTestId('usage-kpi-tokens-out');
    expect(tokensOut).toHaveTextContent(formatNumber(expectedOut));
    expect(screen.getByTestId('usage-kpi-cpu-hours')).toHaveTextContent('CPU·小时');
    expect(screen.getByTestId('usage-kpi-tasks')).toHaveTextContent('任务数');
    expect(await screen.findByTestId('plots-usage-line')).toBeInTheDocument();

    const plan = await screen.findByTestId('usage-plan-tokens');
    expect(plan).toHaveTextContent('1,850,000');
    expect(plan).toHaveTextContent('4,000,000');
    expect(screen.getByText('每日明细')).toBeInTheDocument();
    // 趋势图附带隐藏数据表（图表文本等价），日期在明细表与数据表各出现一次。
    expect(screen.getAllByText(rows[0].date).length).toBeGreaterThan(0);
  });

  it('预算达到 80% 时显示预警', async () => {
    server.use(
      http.get('*/api/v1/tidal/status', () =>
        HttpResponse.json({
          success: true,
          data: statusPayload(
            createQuota({ daily_tokens_used: 3_600_000, daily_tokens_limit: 4_000_000 }),
          ),
          error: null,
          meta: null,
        }),
      ),
    );
    renderApp({ initialEntries: ['/usage'], session: employeeSession });
    expect(
      await screen.findByTestId('usage-budget-warning', undefined, { timeout: 20000 }),
    ).toHaveTextContent('预算接近上限');
  });

  it('预算用尽时显示错误并提示拒绝新任务', async () => {
    server.use(
      http.get('*/api/v1/tidal/status', () =>
        HttpResponse.json({
          success: true,
          data: statusPayload(
            createQuota({ daily_cpu_hours_used: 48, daily_cpu_hours_limit: 48 }),
          ),
          error: null,
          meta: null,
        }),
      ),
    );
    renderApp({ initialEntries: ['/usage'], session: employeeSession });
    expect(
      await screen.findByTestId('usage-budget-exhausted', undefined, { timeout: 20000 }),
    ).toHaveTextContent('今日预算已用尽');
  });
});