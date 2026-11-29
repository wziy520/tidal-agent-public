import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import SchedulingPage from '../src/pages/SchedulingPage';
import { employeeSession, auditorSession, platformAdminSession, seedSession } from './session';
import { renderApp, renderWithProviders } from './renderWithProviders';

async function openScheduling() {
  seedSession(platformAdminSession);
  renderWithProviders(<SchedulingPage />, { session: platformAdminSession });
  expect(
    await screen.findByRole('heading', { name: '调度策略控制台' }, { timeout: 60000 }),
  ).toBeInTheDocument();
  expect(await screen.findByTestId('policy-version', undefined, { timeout: 60000 })).toHaveTextContent(
    'v3',
  );
}

describe('调度策略控制台（E7b）', () => {
  it('employee 访问 /admin/scheduling 显示 403，不渲染策略编辑器', async () => {
    renderApp({ initialEntries: ['/admin/scheduling'], session: employeeSession });
    expect(await screen.findByText('无访问权限')).toBeInTheDocument();
    expect(screen.queryByText('调度策略控制台')).not.toBeInTheDocument();
  });

  it('auditor 无权编辑调度策略（platform-admin 专属）', async () => {
    renderApp({ initialEntries: ['/admin/scheduling'], session: auditorSession });
    expect(await screen.findByText('无访问权限')).toBeInTheDocument();
    expect(screen.queryByText('调度策略控制台')).not.toBeInTheDocument();
  });

  it('platform-admin 看到默认 P0/P1/P2 band、任务类型映射与版本信息', { timeout: 240_000 }, async () => {
    await openScheduling();
    const names = screen.getAllByTestId('band-name').map((node) => (node as HTMLInputElement).value);
    expect(names).toEqual(['P0', 'P1', 'P2']);
    expect(screen.getByLabelText('P0 权重')).toHaveValue('100');
    expect(screen.getByLabelText('P1 可抢占低 band')).not.toBeChecked();
    expect(screen.getByLabelText('P0 可抢占低 band')).toBeChecked();
    expect(
      screen.getByRole('combobox', { name: 'code_dev 默认 Band' }).closest('.ant-select'),
    ).toHaveTextContent('P1');
    expect(screen.getByLabelText('BU data-platform 权重')).toHaveValue('1.5');
    expect(screen.getByText('策略版本 v3')).toBeInTheDocument();
  });

  it('band 权重为 0 时展示校验错误并禁用保存', { timeout: 240_000 }, async () => {
    await openScheduling();
    const weight = screen.getByLabelText('P0 权重');
    fireEvent.change(weight, { target: { value: '0' } });
    fireEvent.blur(weight);
    expect(await screen.findByText('权重必须大于 0', undefined, { timeout: 60000 })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存策略' })).toBeDisabled();
  });

  it('band 名称重复时展示校验错误并禁用保存', { timeout: 240_000 }, async () => {
    await openScheduling();
    const name = screen.getByLabelText('P1 名称');
    fireEvent.change(name, { target: { value: 'P0' } });
    fireEvent.blur(name);
    expect(await screen.findByText('Band 名称不能重复', undefined, { timeout: 60000 })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存策略' })).toBeDisabled();
  });

  it('拖拽 band 可调整顺序（P0 拖到 P1 之后）', { timeout: 240_000 }, async () => {
    await openScheduling();
    const rows = screen.getAllByTestId('band-row');
    fireEvent.dragStart(rows[0]);
    fireEvent.dragOver(rows[1]);
    fireEvent.drop(rows[1]);
    await waitFor(() => {
      const names = screen
        .getAllByTestId('band-name')
        .map((node) => (node as HTMLInputElement).value);
      expect(names).toEqual(['P1', 'P0', 'P2']);
    });
  });

  it('保存策略递增版本并给出审计提示', { timeout: 240_000 }, async () => {
    const user = userEvent.setup();
    await openScheduling();
    const weight = screen.getByLabelText('P0 权重');
    fireEvent.change(weight, { target: { value: '120' } });
    fireEvent.blur(weight);
    await user.click(screen.getByRole('button', { name: '保存策略' }));
    expect(
      await screen.findByText('已保存版本 v4（变更已记录审计）', undefined, { timeout: 60000 }),
    ).toBeInTheDocument();
    expect(screen.getByTestId('policy-version')).toHaveTextContent('v4');
  });

  it('任务类型默认 Band 可修改且保持可保存', { timeout: 240_000 }, async () => {
    await openScheduling();
    const select = screen.getByRole('combobox', { name: 'code_dev 默认 Band' });
    fireEvent.mouseDown(select);
    await waitFor(() => {
      expect(document.querySelector('.ant-select-item-option[title="P2"]')).not.toBeNull();
    });
    fireEvent.click(document.querySelector('.ant-select-item-option[title="P2"]') as Element);
    await waitFor(() => {
      expect(
        screen.getByRole('combobox', { name: 'code_dev 默认 Band' }).closest('.ant-select'),
      ).toHaveTextContent('P2');
    });
    expect(screen.getByRole('button', { name: '保存策略' })).toBeEnabled();
  });
});