/**
 * vitest 专用的 @ant-design/plots 桩：图表依赖 canvas，jsdom 不渲染。
 * 组件只依赖图表周围的数字卡与说明文字做行为断言。
 */

interface StubProps {
  data?: unknown;
  children?: React.ReactNode;
}

export function Gauge({ data }: StubProps) {
  const target =
    typeof data === 'object' && data !== null && 'target' in data
      ? String((data as { target: unknown }).target)
      : '';
  return <div data-testid="plots-gauge" data-target={target} />;
}

export function DualAxes(_props: StubProps) {
  return <div data-testid="plots-dual-axes" />;
}

export function Bar(_props: StubProps) {
  return <div data-testid="plots-bar" />;
}

export function Line(_props: StubProps) {
  return <div data-testid="plots-usage-line" />;
}

export default { Gauge, DualAxes, Bar, Line };