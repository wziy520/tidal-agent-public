/**
 * TidalAgent 设计 token。
 *
 * 命名约定：颜色按语义（brand / text / surface / semantic）而非外观；
 * 间距取 4pt 基线、8pt 节奏；动效统一 140–260ms，使用同一缓动曲线。
 * 所有文字前景/背景对均按 WCAG AA ≥ 4.5:1 选取（见 styles/contrast.ts）。
 */

export type StatusTone = 'neutral' | 'info' | 'success' | 'warning' | 'error' | 'accent';

export interface ToneStyle {
  color: string;
  background: string;
  borderColor: string;
}

/** 徽标/状态标签语义色。前景/背景对均满足 WCAG AA ≥ 4.5:1。 */
export const TONE_STYLES: Record<StatusTone, ToneStyle> = {
  neutral: { color: '#434343', background: '#f5f5f5', borderColor: '#d9d9d9' },
  info: { color: '#0958d9', background: '#e6f4ff', borderColor: '#91caff' },
  success: { color: '#166534', background: '#f0fdf4', borderColor: '#bbf7d0' },
  warning: { color: '#ad4e00', background: '#fff7e6', borderColor: '#ffd591' },
  error: { color: '#cf1322', background: '#fff1f0', borderColor: '#ffccc7' },
  accent: { color: '#0e7490', background: '#ecfeff', borderColor: '#a5f3fc' },
};

/** 把 antd 预设色名映射到高对比语义色，供既有元数据复用。 */
export function toneFromPreset(color: string | undefined): StatusTone {
  switch (color) {
    case 'success':
    case 'green':
      return 'success';
    case 'error':
    case 'red':
    case 'volcano':
      return 'error';
    case 'warning':
    case 'gold':
    case 'orange':
    case 'yellow':
      return 'warning';
    case 'processing':
    case 'blue':
    case 'geekblue':
    case 'cyan':
    case 'purple':
      return 'info';
    case 'default':
    case undefined:
      return 'neutral';
    default:
      return 'info';
  }
}

/** 潮汐品牌色阶：teal 为主，深色端用于侧栏与登录品牌面。 */
export const COLOR = {
  brand: {
    50: '#ecfeff',
    100: '#cffafe',
    200: '#a5f3fc',
    300: '#67e8f9',
    400: '#22d3ee',
    500: '#06a6bf',
    600: '#0b8aa3',
    700: '#0e7490',
    800: '#155e75',
    900: '#072b33',
  },
  text: {
    primary: '#102a33',
    secondary: '#52656d',
    tertiary: '#5f727a',
    quaternary: '#63767e',
    inverse: '#f4fbfc',
    inverseMuted: '#a9c9d1',
  },
  surface: {
    canvas: '#f3f7f8',
    raised: '#ffffff',
    sunken: '#eef3f5',
    tint: '#f6fafb',
    inverse: '#072b33',
    inverseRaised: '#0b3a46',
  },
  border: {
    subtle: '#eaf0f2',
    strong: '#d7e2e6',
    inverse: 'rgba(255, 255, 255, 0.14)',
  },
  semantic: {
    success: '#1f7a3a',
    warning: '#9a5b00',
    error: '#b42318',
    info: '#0b6e99',
  },
  accent: {
    aqua: '#22d3ee',
    aquaSoft: 'rgba(34, 211, 238, 0.14)',
  },
} as const;

/** 4pt 基线；键为刻度倍数，值为 px。 */
export const SPACE: Record<number, number> = {
  1: 4,
  2: 8,
  3: 12,
  4: 16,
  5: 20,
  6: 24,
  8: 32,
  10: 40,
  12: 48,
  16: 64,
};

export const RADIUS = {
  sm: 6,
  md: 8,
  lg: 12,
  xl: 16,
  pill: 999,
} as const;

export const SHADOW = {
  card: '0 1px 2px rgba(16, 42, 51, 0.04), 0 10px 28px -20px rgba(16, 42, 51, 0.18)',
  raised: '0 2px 4px rgba(16, 42, 51, 0.05), 0 18px 40px -24px rgba(16, 42, 51, 0.24)',
  inset: 'inset 0 1px 0 rgba(255, 255, 255, 0.6)',
  focus: '0 0 0 3px rgba(14, 116, 144, 0.22)',
} as const;

export const TYPE = {
  family:
    "'Inter', 'SF Pro Text', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', system-ui, -apple-system, sans-serif",
  mono: "ui-monospace, 'SFMono-Regular', 'JetBrains Mono', Menlo, Consolas, monospace",
  size: {
    xs: 12,
    sm: 13,
    base: 14,
    lg: 16,
    xl: 20,
    '2xl': 26,
    '3xl': 32,
  },
  lineHeight: {
    tight: 1.25,
    base: 1.55,
    relaxed: 1.7,
  },
  weight: {
    regular: 400,
    medium: 500,
    semibold: 600,
    bold: 700,
  },
} as const;

export const MOTION = {
  fast: '140ms',
  base: '180ms',
  slow: '260ms',
  easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)',
} as const;

/** 图表统一色板：与品牌 teal 对齐，顺序色用于多系列。 */
export const CHART_COLORS = {
  primary: COLOR.brand[700],
  secondary: COLOR.semantic.success,
  warning: COLOR.semantic.warning,
  danger: COLOR.semantic.error,
  info: COLOR.semantic.info,
  muted: '#7b8f96',
  grid: 'rgba(16, 42, 51, 0.07)',
  sequence: [
    COLOR.brand[700],
    COLOR.brand[400],
    COLOR.semantic.success,
    COLOR.semantic.info,
    COLOR.semantic.warning,
    COLOR.semantic.error,
  ],
} as const;

/** 供内联样式复用的 CSS 变量名（值与 console.css 的 :root 保持一致）。 */
export const CSS_VAR = {
  primary: 'var(--ta-primary)',
  text: 'var(--ta-text)',
  textSecondary: 'var(--ta-text-secondary)',
  border: 'var(--ta-border)',
  surface: 'var(--ta-surface)',
  canvas: 'var(--ta-canvas)',
  radius: 'var(--ta-radius)',
  radiusLg: 'var(--ta-radius-lg)',
  shadowCard: 'var(--ta-shadow-card)',
} as const;