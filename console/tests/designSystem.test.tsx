import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { HeadroomGauge } from '../src/components/dashboard/HeadroomGauge';
import { ReviewQueueSummary } from '../src/components/review/ReviewQueueSummary';
import { appTheme } from '../src/styles/theme';
import {
  CHART_COLORS,
  COLOR,
  MOTION,
  RADIUS,
  SPACE,
  TYPE,
} from '../src/styles/tokens';
import { contrastRatio, MIN_AA_CONTRAST } from '../src/styles/contrast';
import { renderApp, renderWithProviders } from './renderWithProviders';
import { createHeadroom } from '../src/mocks/fixtures';

function tokenColor(key: string): string {
  const token = appTheme.token as Record<string, unknown> | undefined;
  const value = token?.[key];
  if (typeof value !== 'string') throw new Error(`主题 token ${key} 不是颜色`);
  return value;
}

describe('设计系统：潮汐色板、字体、间距与动效 token', () => {
  it('中性文本与语义色在画布底色上均达到 AA', () => {
    for (const key of [
      'colorPrimary',
      'colorText',
      'colorTextSecondary',
      'colorTextTertiary',
      'colorError',
      'colorSuccess',
      'colorWarning',
    ]) {
      expect(
        contrastRatio(tokenColor(key), tokenColor('colorBgLayout')),
        key,
      ).toBeGreaterThanOrEqual(MIN_AA_CONTRAST);
    }
  });

  it('品牌色阶覆盖 50–900，且图表色板与品牌一致', () => {
    expect(COLOR.brand[700]).toBe('#0e7490');
    expect(COLOR.brand[900]).toBe('#072b33');
    expect(CHART_COLORS.primary).toBe(COLOR.brand[700]);
    expect(CHART_COLORS.sequence.length).toBeGreaterThanOrEqual(4);
  });

  it('8pt 间距、圆角、字体与动效使用命名 token 而非魔法数字', () => {
    expect(SPACE[4]).toBe(16);
    expect(SPACE[6]).toBe(24);
    expect(RADIUS.lg).toBe(12);
    expect(TYPE.family).toContain('PingFang SC');
    expect(TYPE.mono).toContain('ui-monospace');
    expect(MOTION.base).toMatch(/ms$/);
    expect(appTheme.token?.fontFamily).toBe(TYPE.family);
  });
});

describe('登录页：品牌潮汐视觉与单一主操作', () => {
  it('使用双栏品牌布局，主背景为纯色深底（无渐变）', async () => {
    renderApp({ initialEntries: ['/login'] });
    const heading = await screen.findByRole('heading', { level: 1, name: '登录' });
    expect(screen.getByTestId('login-brand')).toBeInTheDocument();
    const card = heading.closest('.ant-card');
    expect(card).not.toBeNull();
    const pane = card?.parentElement;
    expect(pane).not.toBeNull();
    const style = window.getComputedStyle(pane as Element);
    expect(style.backgroundImage).not.toContain('gradient');
    expect(contrastRatio(style.backgroundColor, '#ffffff')).toBeGreaterThan(10);
  });

  it('OAuth2 是唯一 primary 按钮，测试账号保持可达', async () => {
    renderApp({ initialEntries: ['/login'] });
    const oauth = await screen.findByRole('button', { name: /企业 OAuth2 登录/ });
    expect(oauth).toHaveClass('ant-btn-primary');
    expect(screen.getByRole('button', { name: /员工/ })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /平台管理员/ })).toBeInTheDocument();
    expect(screen.getByText('开发账号登录')).toBeInTheDocument();
  });
});

describe('审核工作台与潮汐大盘的视觉结构', () => {
  it('审核队列概览区分待审总量与高风险项', () => {
    renderWithProviders(
      <ReviewQueueSummary
        total={5}
        visible={3}
        high={2}
        selected={1}
        pending
      />,
    );
    const summary = screen.getByTestId('review-summary');
    expect(summary).toHaveTextContent('待审总数');
    expect(summary).toHaveTextContent('高风险项');
    expect(summary).toHaveTextContent('已选 1 项');
    // 概览不得产生与风险徽标同名的文本节点（会破坏风险排序断言）。
    expect(screen.queryByText('高风险')).not.toBeInTheDocument();
  });

  it('Headroom 使用自绘潮汐仪表：单一可见数值 + 阈值刻度', () => {
    renderWithProviders(<HeadroomGauge snapshot={createHeadroom()} />);
    const dial = screen.getByTestId('headroom-dial');
    expect(dial.querySelector('svg')).not.toBeNull();
    expect(dial).toHaveTextContent('28%');
    expect(dial).toHaveTextContent('0.20');
    expect(dial).toHaveTextContent('0.35');
    expect(screen.getByTestId('headroom-value')).toHaveClass('visually-hidden');
  });
});