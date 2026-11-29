import { useState } from 'react';
import { fireEvent, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { VolumeControlPanel, type VolumeDraft } from '../src/components/scheduling/VolumeControlPanel';
import { clampVolumeValue } from '../src/components/scheduling/policyDraft';
import { renderWithProviders } from './renderWithProviders';

const initialVolume: VolumeDraft = {
  global_concurrency_cap: 10000,
  admission_rate_per_cycle: 500,
  cycle_interval_s: 5,
  density_cap_per_node: 96,
  batch_max: 500,
  global_paused: false,
  paused_tenants: [],
  overrides: [{ tenant: 't-team-data', max_concurrent: 50, rate: 20 }],
};

function Harness() {
  const [value, setValue] = useState<VolumeDraft>(initialVolume);
  return <VolumeControlPanel value={value} onChange={setValue} />;
}

describe('量级控制滑杆与租户覆写（E7b）', () => {
  it('clampVolumeValue 将越界输入收束到字段范围', () => {
    expect(clampVolumeValue('global_concurrency_cap', 0)).toBe(1);
    expect(clampVolumeValue('global_concurrency_cap', 999_999)).toBe(100_000);
    expect(clampVolumeValue('density_cap_per_node', 1_200)).toBe(1_000);
    expect(clampVolumeValue('batch_max', Number.NaN)).toBe(1);
  });

  it('滑杆按 Home/End 在最小/最大范围内切换并同步输入框', () => {
    renderWithProviders(<Harness />);
    const slider = screen.getByRole('slider', { name: '全局并发上限滑杆' });
    const input = screen.getByLabelText('全局并发上限输入') as HTMLInputElement;
    expect(input).toHaveValue('10000');

    fireEvent.keyDown(slider, { key: 'End', keyCode: 35, which: 35 });
    expect(input).toHaveValue('100000');

    fireEvent.keyDown(slider, { key: 'Home', keyCode: 36, which: 36 });
    expect(input).toHaveValue('1');
  });

  it('渲染租户覆写行并可新增/删除覆写', { timeout: 180_000 }, async () => {
    const user = userEvent.setup();
    renderWithProviders(<Harness />);
    expect(screen.getByLabelText('租户覆写 1 租户')).toHaveValue('t-team-data');
    expect(screen.getByLabelText('租户覆写 1 最大并发')).toHaveValue('50');
    expect(screen.getByLabelText('租户覆写 1 速率')).toHaveValue('20');

    await user.click(screen.getByRole('button', { name: '添加租户覆写' }));
    expect(screen.getByLabelText('租户覆写 2 租户')).toHaveValue('');
    fireEvent.change(screen.getByLabelText('租户覆写 2 租户'), {
      target: { value: 't-team-ai' },
    });
    fireEvent.blur(screen.getByLabelText('租户覆写 2 租户'));

    await user.click(screen.getByRole('button', { name: '删除 t-team-data 覆写' }));
    expect(screen.queryByLabelText('租户覆写 2 租户')).not.toBeInTheDocument();
  });
});