import { Card, Typography } from 'antd';
import type { HeadroomSnapshot } from '../../api/types';
import { t } from '../../i18n';
import { formatPercent, safeRatio } from '../../utils/format';
import { MetaTag } from '../common/MetaTag';
import { CHART_COLORS, COLOR } from '../../styles/tokens';

export interface HeadroomGaugeProps {
  snapshot: HeadroomSnapshot;
  activePool?: 'default' | 'tp8';
}

const THETA_STOP = 0.2;
const CX = 120;
const CY = 112;
const RADIUS = 84;

function polar(ratio: number, radius = RADIUS): { x: number; y: number } {
  const angle = Math.PI - Math.max(0, Math.min(1, ratio)) * Math.PI;
  return { x: CX + radius * Math.cos(angle), y: CY - radius * Math.sin(angle) };
}

function arcPath(from: number, to: number, radius = RADIUS): string {
  const start = polar(from, radius);
  const end = polar(to, radius);
  return `M ${start.x.toFixed(2)} ${start.y.toFixed(2)} A ${radius} ${radius} 0 0 1 ${end.x.toFixed(2)} ${end.y.toFixed(2)}`;
}

function tick(ratio: number): { x1: number; y1: number; x2: number; y2: number } {
  const inner = polar(ratio, RADIUS - 9);
  const outer = polar(ratio, RADIUS + 7);
  return { x1: inner.x, y1: inner.y, x2: outer.x, y2: outer.y };
}

/** 自绘潮汐半环：单一主数值 + θ_start / θ_stop 刻度，不使用平均化表达。 */
export function HeadroomGauge({ snapshot, activePool = 'default' }: HeadroomGaugeProps) {
  const thresholdStart = snapshot.pool_thresholds[activePool] ?? 0.35;
  const headroom = safeRatio(snapshot.headroom);
  const tone =
    headroom >= thresholdStart ? 'success' : headroom >= THETA_STOP ? 'warning' : 'error';
  const toneLabel =
    tone === 'success'
      ? t('dashboard.headroom.state.ok')
      : tone === 'warning'
        ? t('dashboard.headroom.state.warn')
        : t('dashboard.headroom.state.bad');
  const toneColor =
    tone === 'success'
      ? COLOR.semantic.success
      : tone === 'warning'
        ? COLOR.semantic.warning
        : COLOR.semantic.error;
  const stopTick = tick(THETA_STOP);
  const startTick = tick(thresholdStart);
  const marker = polar(headroom);

  return (
    <Card title={t('dashboard.headroom.title')} size="small" style={{ height: '100%' }}>
      <div
        className="headroom-dial"
        data-testid="headroom-dial"
        role="img"
        aria-label={t('dashboard.headroom.aria', {
          value: formatPercent(headroom),
          state: toneLabel,
          start: thresholdStart.toFixed(2),
          stop: THETA_STOP.toFixed(2),
        })}
      >
        <svg viewBox="0 0 240 150" aria-hidden="true" focusable="false">
          <path
            d={arcPath(0, 1)}
            fill="none"
            stroke={COLOR.surface.sunken}
            strokeWidth="13"
            strokeLinecap="round"
          />
          <path
            d={arcPath(0, headroom)}
            fill="none"
            stroke={toneColor}
            strokeWidth="13"
            strokeLinecap="round"
            data-testid="headroom-arc"
          />
          <line
            {...stopTick}
            stroke={CHART_COLORS.muted}
            strokeWidth="1.5"
            strokeDasharray="2 3"
          />
          <line
            {...startTick}
            stroke={COLOR.brand[700]}
            strokeWidth="1.5"
            strokeDasharray="2 3"
          />
          <circle cx={marker.x} cy={marker.y} r="5.5" fill={toneColor} stroke={COLOR.surface.raised} strokeWidth="2" />
          <text x="30" y="132" className="headroom-dial__tick">
            0
          </text>
          <text x="196" y="132" className="headroom-dial__tick">
            1.0
          </text>
          <text x={stopTick.x2 - 12} y={stopTick.y2 + 16} className="headroom-dial__tick">
            0.20
          </text>
          <text x={startTick.x2 - 6} y={startTick.y2 + 16} className="headroom-dial__tick">
            {thresholdStart.toFixed(2)}
          </text>
          <text x={CX} y={CY - 14} textAnchor="middle" className="headroom-dial__value">
            {formatPercent(headroom)}
          </text>
          <text x={CX} y={CY + 4} textAnchor="middle" className="headroom-dial__caption">
            headroom
          </text>
        </svg>

        <div className="headroom-dial__footer">
          <MetaTag tone={tone === 'error' ? 'error' : tone === 'warning' ? 'warning' : 'success'}>
            {toneLabel}
          </MetaTag>
          <span data-testid="headroom-value" className="visually-hidden">
            {formatPercent(headroom)}
          </span>
        </div>

        <Typography.Text className="headroom-rule">
          {t('dashboard.headroom.rule')}
        </Typography.Text>
        <div className="headroom-facts">
          <span>
            {t('dashboard.headroom.threshold', {
              start: thresholdStart.toFixed(2),
              stop: THETA_STOP.toFixed(2),
            })}
          </span>
          <span>·</span>
          <span>
            {t('dashboard.headroom.pool', {
              pool: activePool,
              value: thresholdStart.toFixed(2),
            })}
          </span>
        </div>
      </div>
    </Card>
  );
}