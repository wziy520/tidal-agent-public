import { useState } from 'react';
import { Card, Space, Typography } from 'antd';
import { localizedMap, t } from '../../i18n';
import { formatPercent, safeRatio } from '../../utils/format';
import { MetaTag } from '../common/MetaTag';
import { CHART_COLORS } from '../../styles/tokens';

export interface MarginBarsProps {
  margins: Record<string, number>;
  thresholds: Record<string, number>;
}

const SIGNAL_LABEL: Record<string, string> = localizedMap({
  ttft: 'dashboard.margins.ttft',
  tpot: 'dashboard.margins.tpot',
  queue_depth: 'dashboard.margins.queue_depth',
  kv_cache: 'dashboard.margins.kv_cache',
  cpu: 'dashboard.margins.cpu',
  mem: 'dashboard.margins.mem',
  psi: 'dashboard.margins.psi',
});

function marginColor(value: number, threshold: number): string {
  if (value >= threshold) return CHART_COLORS.secondary;
  if (value >= 0.2) return CHART_COLORS.warning;
  return CHART_COLORS.danger;
}

export function MarginBars({ margins, thresholds }: MarginBarsProps) {
  const [expanded, setExpanded] = useState<string | null>(null);
  const defaultThreshold = thresholds.default ?? 0.35;
  const rows = Object.entries(margins)
    .map(([key, value]) => ({ key, value: safeRatio(value), threshold: thresholds[key] ?? defaultThreshold }))
    .sort((a, b) => a.value - b.value);

  return (
    <Card title={t('dashboard.margins.title')} size="small" style={{ height: '100%' }}>
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        {rows.map((row, index) => {
          const isShortBoard = index === 0;
          const isExpanded = expanded === row.key;
          return (
            <div
              key={row.key}
              data-testid={`margin-${row.key}`}
              className={`margin-row${isShortBoard ? ' margin-row--short' : ''}`}
              onClick={() => setExpanded(isExpanded ? null : row.key)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault();
                  setExpanded(isExpanded ? null : row.key);
                }
              }}
              role="button"
              tabIndex={0}
              aria-expanded={isExpanded}
              aria-label={t('dashboard.margins.aria', { label: SIGNAL_LABEL[row.key] ?? row.key })}
            >
              <div className="margin-row__head">
                <Space size={4}>
                  <Typography.Text strong={isShortBoard}>
                    {SIGNAL_LABEL[row.key] ?? row.key}
                  </Typography.Text>
                  {isShortBoard ? (
                    <MetaTag tone="warning">{t('dashboard.headroom.shortBoard')}</MetaTag>
                  ) : null}
                </Space>
                <span className="margin-row__value">{formatPercent(row.value)}</span>
              </div>
              <div
                className="margin-bar-track"
                role="progressbar"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={Math.round(row.value * 100)}
                aria-label={t('dashboard.margins.aria', {
                  label: SIGNAL_LABEL[row.key] ?? row.key,
                })}
              >
                <div
                  className="margin-bar-fill"
                  style={{
                    width: `${Math.round(row.value * 100)}%`,
                    background: marginColor(row.value, row.threshold),
                  }}
                />
              </div>
              {isExpanded ? (
                <Typography.Text className="margin-row__raw">
                  {t('dashboard.margins.raw', { value: row.value.toFixed(3) })} ·{' '}
                  {t('dashboard.margins.redline', { value: row.threshold.toFixed(2) })}
                </Typography.Text>
              ) : null}
            </div>
          );
        })}
      </Space>
    </Card>
  );
}