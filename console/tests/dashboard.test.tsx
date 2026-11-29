import { useState } from 'react';
import { screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { http, HttpResponse } from 'msw';
import type { ThroughputPoint } from '../src/api/types';
import { HeadroomGauge } from '../src/components/dashboard/HeadroomGauge';
import { MarginBars } from '../src/components/dashboard/MarginBars';
import { QueueSummaryCards } from '../src/components/dashboard/QueueSummaryCards';
import { TenantUsageTop, type UsageMetric } from '../src/components/dashboard/TenantUsageTop';
import { ThroughputChart, type ThroughputWindow } from '../src/components/dashboard/ThroughputChart';
import { WindowStatusCard } from '../src/components/dashboard/WindowStatusCard';
import {
  createHeadroom,
  createQueueSummary,
  createUsageTop,
  createWindowState,
} from '../src/mocks/fixtures';
import { server } from '../src/mocks/server';
import { employeeSession } from './session';
import { renderApp, renderWithProviders } from './renderWithProviders';

afterEach(() => {
  vi.useRealTimers();
});

const points: ThroughputPoint[] = [
  { ts: new Date(Date.now() - 60_000).toISOString(), queued: 40, running: 18, completed: 12 },
  { ts: new Date().toISOString(), queued: 45, running: 17, completed: 15 },
];

describe('潮汐大盘组件（TC-14）', () => {
  it('窗口倒计时以服务端 server_time 校正客户端时钟漂移', () => {
    vi.useFakeTimers();
    const clientNow = new Date('2026-11-22T20:05:00.000Z');
    vi.setSystemTime(clientNow);
    // 服务端认为“现在”比客户端慢 5 分钟；下次切换在服务端 2 小时后
    const serverNow = new Date(clientNow.getTime() - 5 * 60_000);
    const window = createWindowState({
      server_time: serverNow.toISOString(),
      next_transition: new Date(serverNow.getTime() + 2 * 3_600_000).toISOString(),
    });
    renderWithProviders(<WindowStatusCard window={window} />);
    expect(screen.getByTestId('window-countdown')).toHaveTextContent('02:00:00');
    expect(screen.getByText('自动日历')).toBeInTheDocument();
  });

  it('关闭与排水状态展示对应标签与提示', () => {
    const { rerender } = renderWithProviders(
      <WindowStatusCard
        window={createWindowState({ open: false, state: 'CLOSED', next_transition: new Date(Date.now() + 3_600_000).toISOString() })}
      />,
    );
    expect(screen.getByText('已关闭')).toBeInTheDocument();
    rerender(
      <WindowStatusCard
        window={createWindowState({
          open: false,
          state: 'DRAINING',
          drain_start: new Date(Date.now() + 900_000).toISOString(),
        })}
      />,
    );
    expect(screen.getByText('排水中')).toBeInTheDocument();
    expect(screen.getByText('新任务将暂停准入')).toBeInTheDocument();
  });

  it('Headroom 仪表取 min 合成值并标注阈值，禁止平均', () => {
    const snapshot = createHeadroom();
    renderWithProviders(<HeadroomGauge snapshot={snapshot} />);
    expect(screen.getByTestId('headroom-value')).toHaveTextContent('28%');
    expect(screen.getByText('headroom = 各信号裕量的最小值（短板决定，禁止平均）')).toBeInTheDocument();
    expect(screen.getByText(/θ_start 0\.35 · θ_stop 0\.20/)).toBeInTheDocument();
    expect(screen.getByText('接近阈值')).toBeInTheDocument();
    const min = Math.min(...Object.values(snapshot.margins));
    expect(Math.round(min * 100)).toBe(28);
  });

  it('信号裕量升序排列，短板高亮并可展开原始值/红线', async () => {
    const user = userEvent.setup();
    renderWithProviders(
      <MarginBars
        margins={{ ttft: 0.62, kv_cache: 0.28, cpu: 0.55 }}
        thresholds={{ default: 0.35 }}
      />,
    );
    const rows = ['margin-kv_cache', 'margin-cpu', 'margin-ttft'].map((id) =>
      screen.getByTestId(id),
    );
    expect(within(rows[0]).getByText('短板')).toBeInTheDocument();
    expect(rows[0].textContent).toContain('KV 缓存占用');
    await user.click(rows[0]);
    expect(screen.getByText(/原始裕量 0\.280/)).toBeInTheDocument();
    expect(screen.getByText(/红线 0\.35/)).toBeInTheDocument();
  });

  it('队列四卡与趋势箭头', () => {
    renderWithProviders(<QueueSummaryCards summary={createQueueSummary()} />);
    expect(screen.getByText('排队中')).toBeInTheDocument();
    expect(screen.getByText('运行中')).toBeInTheDocument();
    expect(screen.getByText('今日准入')).toBeInTheDocument();
    expect(screen.getByText('今日完成')).toBeInTheDocument();
    expect(screen.getByText('230')).toBeInTheDocument();
    expect(screen.getByText('15 分钟变化 ↑ 6')).toBeInTheDocument();
  });

  it('吞吐图支持 1h/6h/24h 切换并渲染图表桩', async () => {
    const user = userEvent.setup();
    const onWindowChange = vi.fn<(w: ThroughputWindow) => void>();
    renderWithProviders(
      <ThroughputChart
        data={points}
        window="1h"
        onWindowChange={onWindowChange}
        realtime
      />,
    );
    expect(screen.getByTestId('plots-dual-axes')).toBeInTheDocument();
    expect(screen.getByText(/实时累积视图/)).toBeInTheDocument();
    await user.click(screen.getByText('近 24 小时'));
    expect(onWindowChange).toHaveBeenCalledWith('24h');
  });

  it('租户用量 Top10 可在 CPU·h 与 tokens 口径间切换', async () => {
    const user = userEvent.setup();
    function Harness() {
      const [metric, setMetric] = useState<UsageMetric>('cpu_hours');
      return (
        <TenantUsageTop rows={createUsageTop()} metric={metric} onMetricChange={setMetric} />
      );
    }
    renderWithProviders(<Harness />);
    expect(screen.getByText('数据平台团队')).toBeInTheDocument();
    expect(screen.getByText('860 CPU·h')).toBeInTheDocument();
    await user.click(screen.getByText('tokens'));
    expect(await screen.findByText('18,400,000')).toBeInTheDocument();
  });

  it('大盘页面聚合窗口/headroom/吞吐/用量', async () => {
    renderApp({ initialEntries: ['/dashboard'], session: employeeSession });
    expect(await screen.findByText('潮汐窗口', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(await screen.findByText('Headroom 余量', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect((await screen.findByTestId('headroom-value', undefined, { timeout: 20000 })).textContent).toBe('28%');
    expect(await screen.findByTestId('margin-kv_cache', undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(await screen.findByText('租户用量 Top10', undefined, { timeout: 20000 })).toBeInTheDocument();
    // 员工只能看到本人租户的用量（后端按租户隔离）；顶栏也会显示同名。
    expect((await screen.findAllByText('员工小王', undefined, { timeout: 20000 })).length).toBeGreaterThan(0);
  });

  it('指标端点失败时降级为实时累积视图并保留状态数据', async () => {
    server.use(
      http.get('*/api/v1/tidal/metrics', () =>
        HttpResponse.json(
          { success: false, data: null, error: { code: 'UpstreamError', message: 'down' }, meta: null },
          { status: 502 },
        ),
      ),
    );
    renderApp({ initialEntries: ['/dashboard'], session: employeeSession });
    expect(await screen.findByText(/实时累积视图/, undefined, { timeout: 20000 })).toBeInTheDocument();
    expect(await screen.findByText('潮汐窗口', undefined, { timeout: 20000 })).toBeInTheDocument();
  });

  it('窗口关闭时展示头部横幅而非整页错误', async () => {
    server.use(
      http.get('*/api/v1/tidal/status', () =>
        HttpResponse.json({
          success: true,
          data: {
            window: createWindowState({
              open: false,
              state: 'CLOSED',
              next_transition: new Date(Date.now() + 8 * 3_600_000).toISOString(),
            }),
            headroom: { ...createHeadroom(), window_open: false, admittable: false },
            summary: createQueueSummary(),
          },
          error: null,
          meta: null,
        }),
      ),
    );
    renderApp({ initialEntries: ['/dashboard'], session: employeeSession });
    expect(
      await screen.findByText('当前不接受新任务，已排队任务将在下个窗口执行。', undefined, { timeout: 20000 }),
    ).toBeInTheDocument();
  });
});