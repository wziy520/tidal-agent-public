import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { ReviewItem } from '../src/api/reviewTypes';
import {
  DANGER_TEXT_COLOR,
  REVIEW_STATE_META,
  RISK_META,
  SECONDARY_TEXT_COLOR,
} from '../src/api/reviewTypes';
import { ReviewCard } from '../src/components/review/ReviewCard';
import { RiskBadge } from '../src/components/review/RiskBadge';
import { renderWithProviders } from './renderWithProviders';

function channel(value: number): number {
  const normalised = value / 255;
  return normalised <= 0.03928
    ? normalised / 12.92
    : ((normalised + 0.055) / 1.055) ** 2.4;
}

function luminance(hex: string): number {
  const value = hex.replace('#', '');
  const [r, g, b] = [0, 2, 4].map((offset) =>
    channel(Number.parseInt(value.slice(offset, offset + 2), 16)),
  );
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrast(foreground: string, background: string): number {
  const [light, dark] = [luminance(foreground), luminance(background)].sort(
    (a, b) => b - a,
  );
  return (light + 0.05) / (dark + 0.05);
}

const ITEM: ReviewItem = {
  id: 'rv-contrast',
  task_id: 'task-contrast',
  tenant_id: 't-employee',
  owner_uid: 'u-employee',
  title: '对比度检查产物',
  task_type: 'review',
  artifact_uri: 's3://tidal-artifacts/t-employee/task-contrast/patch.diff',
  diff_summary: '+    lock = acquire(event.id)',
  document_preview: null,
  ai_self_review: '低风险变更。',
  risk_level: 'medium',
  review_state: 'pending',
  created_at: new Date().toISOString(),
  adopted_at: null,
  distribution: [],
  distribution_receipt: [],
};

describe('审核工作台可访问性（WCAG AA 对比度）', () => {
  it('风险徽标前景/背景对比度 ≥ 4.5:1', () => {
    for (const level of ['high', 'medium', 'low'] as const) {
      const meta = RISK_META[level];
      expect(contrast(meta.fg, meta.bg)).toBeGreaterThanOrEqual(4.5);
    }
  });

  it('驳回按钮与次级文本对比度 ≥ 4.5:1', () => {
    expect(contrast(DANGER_TEXT_COLOR, '#ffffff')).toBeGreaterThanOrEqual(4.5);
    expect(contrast(SECONDARY_TEXT_COLOR, '#ffffff')).toBeGreaterThanOrEqual(4.5);
  });

  it('风险徽标渲染高对比配色', () => {
    renderWithProviders(<RiskBadge level="medium" />);
    const badge = screen.getByTestId('risk-badge-medium');
    expect(badge.style.color).toBe('rgb(173, 78, 0)');
    expect(badge.style.backgroundColor).toBe('rgb(255, 247, 230)');
  });

  it('审核卡片的驳回按钮使用高对比前景色', () => {
    renderWithProviders(
      <ReviewCard
        item={ITEM}
        selected={false}
        onSelectChange={() => undefined}
        onAdopt={() => undefined}
        onReject={() => undefined}
        onAdoptWithEdits={() => undefined}
        onDetail={() => undefined}
      />,
    );
    const reject = screen.getByRole('button', { name: '驳回' });
    expect(reject.style.color).toBe('rgb(207, 19, 34)');
  });

  it('已采纳历史标签文案可用', () => {
    expect(REVIEW_STATE_META.adopted.label).toBe('已采纳');
    expect(REVIEW_STATE_META.rejected.label).toBe('已驳回');
  });
});