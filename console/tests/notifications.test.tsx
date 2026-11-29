import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import * as notificationsApi from '../src/api/notifications';
import type { NotificationPreferenceUpdate } from '../src/api/types';
import { NotificationPreferenceForm } from '../src/components/notifications/NotificationPreferenceForm';
import { createNotificationPreferences } from '../src/mocks/fixtures';
import { renderApp, renderWithProviders } from './renderWithProviders';
import { employeeSession } from './session';

type SaveFn = (payload: NotificationPreferenceUpdate) => Promise<void>;
const preference = createNotificationPreferences()['u-employee'];

describe('通知偏好（Q-013 按 uid 通知）', () => {
  it('回显已保存的渠道、事件、webhook 与邮箱', () => {
    renderWithProviders(<NotificationPreferenceForm preference={preference} onSave={vi.fn()} />);

    expect(screen.getByRole('checkbox', { name: '站内信' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '邮件' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '任务成功' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: '任务失败' })).toBeChecked();
    expect(screen.getByLabelText('通知邮箱')).toHaveValue('employee@example.com');
  });

  it('切换渠道与事件后保存提交完整偏好载荷', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn<SaveFn>(async () => undefined);
    renderWithProviders(<NotificationPreferenceForm preference={preference} onSave={onSave} />);

    await user.click(screen.getByRole('checkbox', { name: 'IM 即时消息' }));
    await user.click(screen.getByRole('checkbox', { name: '结算确认' }));
    fireEvent.change(screen.getByLabelText('IM Webhook'), {
      target: { value: 'https://im.example.com/hooks/abc' },
    });
    await user.click(screen.getByRole('button', { name: '保存偏好' }));

    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave.mock.calls[0][0]).toMatchObject({
      channels: expect.arrayContaining(['im', 'email', 'inapp']),
      events: expect.arrayContaining(['task.succeeded', 'task.failed', 'settlement.confirmed']),
      im_webhook: 'https://im.example.com/hooks/abc',
      email: 'employee@example.com',
    });
  });

  it('非法邮箱与 webhook 阻止保存并提示', async () => {
    const user = userEvent.setup();
    const onSave = vi.fn<SaveFn>(async () => undefined);
    renderWithProviders(<NotificationPreferenceForm preference={preference} onSave={onSave} />);

    const email = screen.getByLabelText('通知邮箱');
    fireEvent.change(email, { target: { value: 'not-an-email' } });
    fireEvent.change(screen.getByLabelText('IM Webhook'), {
      target: { value: 'ftp://im.example.com/hook' },
    });
    await user.click(screen.getByRole('button', { name: '保存偏好' }));

    expect(await screen.findByText('邮箱格式不正确')).toBeInTheDocument();
    expect(await screen.findByText('仅支持 http/https 地址')).toBeInTheDocument();
    expect(onSave).not.toHaveBeenCalled();
  });

  it('通知页读取偏好，保存 PUT 后服务端存储为新邮箱', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/notifications'], session: employeeSession });

    const email = await screen.findByLabelText('通知邮箱', undefined, { timeout: 20000 });
    expect(email).toHaveValue('employee@example.com');

    fireEvent.change(email, { target: { value: 'new-mail@example.com' } });
    await user.click(screen.getByRole('button', { name: '保存偏好' }));

    await waitFor(
      async () => {
        const stored = await notificationsApi.getPreferences();
        expect(stored.email).toBe('new-mail@example.com');
      },
      { timeout: 20000 },
    );
  });
});