import type { ReactNode } from 'react';
import { QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, screen, waitFor, within } from '@testing-library/react';
import { http } from 'msw';
import { afterEach, describe, expect, it, vi } from 'vitest';
import * as schedulingApi from '../src/api/scheduling';
import type { LiveVolume } from '../src/api/types';
import { LiveVolumePanel } from '../src/components/scheduling/LiveVolumePanel';
import { useLiveVolume } from '../src/hooks/useScheduling';
import { createLiveVolume } from '../src/mocks/schedulingFixtures';
import { server } from '../src/mocks/server';
import { respondOk } from '../src/mocks/httpUtils';
import { createTestQueryClient, renderWithProviders } from './renderWithProviders';
import { platformAdminSession, seedSession } from './session';

afterEach(() => {
  vi.useRealTimers();
});

async function openLive() {
  seedSession(platformAdminSession);
  renderWithProviders(<LiveVolumePanel />, { session: platformAdminSession });
  expect(
    await screen.findByTestId('live-running', undefined, { timeout: 60000 }),
  ).toBeInTheDocument();
}

describe('实时调度量级大盘（E7b）', () => {
  it('渲染 running/admitted/queue_depth/headroom/available_slots 与策略版本', { timeout: 240_000 }, async () => {
    await openLive();
    expect(screen.getByTestId('live-running')).toHaveTextContent('742');
    expect(screen.getByTestId('live-admitted')).toHaveTextContent('468');
    expect(screen.getByTestId('live-queue-depth')).toHaveTextContent('1,390');
    expect(screen.getByTestId('live-available-slots')).toHaveTextContent('26');
    expect(screen.getByTestId('live-headroom')).toHaveTextContent('28%');
    expect(screen.getByTestId('live-policy-version')).toHaveTextContent('v3');
    expect(screen.getByText('每 5 秒轮询 GET /api/v1/scheduling/live')).toBeInTheDocument();
  });

  it('per_tenant_running 表格展示各租户运行量与准入状态', { timeout: 240_000 }, async () => {
    await openLive();
    const row = await screen.findByText('t-team-ai', undefined, { timeout: 60000 });
    const tableRow = row.closest('tr');
    expect(tableRow).not.toBeNull();
    expect(within(tableRow as HTMLElement).getByText('210')).toBeInTheDocument();
    expect(within(tableRow as HTMLElement).getByText('允许准入')).toBeInTheDocument();
  });

  it('全局暂停时显示告警、可用名额为 0，租户行标记已暂停', { timeout: 240_000 }, async () => {
    server.use(
      http.get('*/api/v1/scheduling/live', () =>
        respondOk({
          ...createLiveVolume(),
          paused: true,
          paused_tenants: ['t-team-data'],
          available_slots: 0,
        }),
      ),
    );
    await openLive();
    expect(
      await screen.findByText('全局调度已暂停：新任务停止准入。', undefined, { timeout: 60000 }),
    ).toBeInTheDocument();
    expect(screen.getByTestId('live-available-slots')).toHaveTextContent('0');
    const pausedRow = document.querySelector('tr[data-row-key="t-team-data"]');
    expect(pausedRow).not.toBeNull();
    expect(within(pausedRow as HTMLElement).getByText('已暂停')).toBeInTheDocument();
  });

  it('实时量级每 5 秒轮询一次', async () => {
    vi.useFakeTimers();
    const liveSpy = vi.spyOn(schedulingApi, 'live').mockResolvedValue(createLiveVolume());
    const queryClient = createTestQueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );

    const { result } = renderHook(() => useLiveVolume(), { wrapper });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.data?.running).toBe(742);
    expect(liveSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000);
    });
    expect(liveSpy).toHaveBeenCalledTimes(2);
  });

  it('大盘数值随轮询数据刷新', { timeout: 240_000 }, async () => {
    const next: LiveVolume = { ...createLiveVolume(), running: 800, available_slots: 12 };
    server.use(http.get('*/api/v1/scheduling/live', () => respondOk(next)));
    await openLive();
    await waitFor(() => expect(screen.getByTestId('live-running')).toHaveTextContent('800'));
    expect(screen.getByTestId('live-available-slots')).toHaveTextContent('12');
  });
});