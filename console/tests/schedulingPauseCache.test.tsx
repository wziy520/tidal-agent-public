import type { ReactNode } from 'react';
import { QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import * as schedulingApi from '../src/api/scheduling';
import type { SchedulingPolicy } from '../src/api/types';
import {
  usePauseScheduling,
  useResumeScheduling,
  useSchedulingPolicy,
} from '../src/hooks/useScheduling';
import { queryKeys } from '../src/api/queryKeys';
import { createSchedulingPolicy } from '../src/mocks/schedulingFixtures';
import { createTestQueryClient } from './renderWithProviders';

function setup() {
  let serverPolicy: SchedulingPolicy = createSchedulingPolicy();

  vi.spyOn(schedulingApi, 'getPolicy').mockImplementation(async () => serverPolicy);
  const pauseSpy = vi.spyOn(schedulingApi, 'pause').mockImplementation(async (scope) => {
    if ('global' in scope) {
      serverPolicy = {
        ...serverPolicy,
        volume: { ...serverPolicy.volume, global_paused: true },
      };
    } else {
      serverPolicy = {
        ...serverPolicy,
        volume: {
          ...serverPolicy.volume,
          paused_tenants: Array.from(
            new Set([...serverPolicy.volume.paused_tenants, scope.tenant_id]),
          ),
        },
      };
    }
    return {
      global_paused: serverPolicy.volume.global_paused,
      paused_tenants: [...serverPolicy.volume.paused_tenants],
    };
  });
  vi.spyOn(schedulingApi, 'resume').mockImplementation(async (scope) => {
    if ('global' in scope) {
      serverPolicy = {
        ...serverPolicy,
        volume: { ...serverPolicy.volume, global_paused: false },
      };
    } else {
      serverPolicy = {
        ...serverPolicy,
        volume: {
          ...serverPolicy.volume,
          paused_tenants: serverPolicy.volume.paused_tenants.filter(
            (tenant) => tenant !== scope.tenant_id,
          ),
        },
      };
    }
    return {
      global_paused: serverPolicy.volume.global_paused,
      paused_tenants: [...serverPolicy.volume.paused_tenants],
    };
  });

  const queryClient = createTestQueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(
    () => ({
      policy: useSchedulingPolicy(),
      pause: usePauseScheduling(),
      resume: useResumeScheduling(),
    }),
    { wrapper },
  );
  return { queryClient, result, pauseSpy };
}

describe('暂停/恢复与策略缓存联动（E7b）', () => {
  it('全局暂停/恢复立即同步 policy 缓存', async () => {
    const { result, queryClient, pauseSpy } = setup();
    await waitFor(() => expect(result.current.policy.data).toBeDefined());

    await act(async () => {
      await result.current.pause.mutateAsync({ global: true });
    });
    expect(pauseSpy).toHaveBeenCalledWith({ global: true });
    expect(
      queryClient.getQueryData<SchedulingPolicy>(queryKeys.scheduling.policy)?.volume
        .global_paused,
    ).toBe(true);
    await waitFor(() =>
      expect(result.current.policy.data?.volume.global_paused).toBe(true),
    );

    await act(async () => {
      await result.current.resume.mutateAsync({ global: true });
    });
    await waitFor(() =>
      expect(result.current.policy.data?.volume.global_paused).toBe(false),
    );
  });

  it('按租户暂停写入 paused_tenants，恢复后移除', async () => {
    const { result } = setup();
    await waitFor(() => expect(result.current.policy.data).toBeDefined());

    await act(async () => {
      await result.current.pause.mutateAsync({ tenant_id: 't-team-qa' });
    });
    await waitFor(() =>
      expect(result.current.policy.data?.volume.paused_tenants).toContain('t-team-qa'),
    );

    await act(async () => {
      await result.current.resume.mutateAsync({ tenant_id: 't-team-qa' });
    });
    await waitFor(() =>
      expect(result.current.policy.data?.volume.paused_tenants).not.toContain('t-team-qa'),
    );
  });
});