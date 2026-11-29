import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { PauseControls, type PauseControlsProps } from '../src/components/scheduling/PauseControls';
import { renderWithProviders } from './renderWithProviders';

function renderControls(overrides: Partial<PauseControlsProps> = {}) {
  const props: PauseControlsProps = {
    globalPaused: false,
    pausedTenants: [],
    canManage: true,
    onPauseGlobal: vi.fn(),
    onResumeGlobal: vi.fn(),
    onPauseTenant: vi.fn(),
    onResumeTenant: vi.fn(),
    ...overrides,
  };
  renderWithProviders(<PauseControls {...props} />);
  return props;
}

describe('暂停/恢复守卫（E7b）', () => {
  it('全局暂停需二次确认后才触发回调', async () => {
    const user = userEvent.setup();
    const props = renderControls();
    await user.click(screen.getByRole('button', { name: '全局暂停' }));
    expect(await screen.findByText('确认全局暂停？', undefined, { timeout: 30000 })).toBeInTheDocument();
    expect(props.onPauseGlobal).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: '确认' }));
    expect(props.onPauseGlobal).toHaveBeenCalledTimes(1);
  });

  it('全局暂停态展示告警，恢复同样需确认', async () => {
    const user = userEvent.setup();
    const props = renderControls({ globalPaused: true });
    expect(screen.getByText('全局调度已暂停：新任务停止准入。')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '恢复全局调度' }));
    expect(await screen.findByText('确认恢复全局调度？', undefined, { timeout: 30000 })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '确认' }));
    expect(props.onResumeGlobal).toHaveBeenCalledTimes(1);
  });

  it('按租户暂停列表可单独恢复', async () => {
    const user = userEvent.setup();
    const props = renderControls({ pausedTenants: ['t-team-qa'] });
    expect(screen.getByText('t-team-qa')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '恢复租户 t-team-qa' }));
    expect(props.onResumeTenant).toHaveBeenCalledWith('t-team-qa');
  });

  it('非平台管理员无法操作暂停/恢复', () => {
    renderControls({ canManage: false, globalPaused: true, pausedTenants: ['t-team-qa'] });
    expect(screen.getByRole('button', { name: '恢复全局调度' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '暂停租户' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '恢复租户 t-team-qa' })).toBeDisabled();
  });

  it('租户 ID 为空时暂停按钮禁用', () => {
    renderControls();
    expect(screen.getByRole('button', { name: '暂停租户' })).toBeDisabled();
  });
});