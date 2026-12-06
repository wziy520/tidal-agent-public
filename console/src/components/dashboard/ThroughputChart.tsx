import { Card, Segmented } from 'antd';
import { DualAxes, type DualAxesConfig } from '@ant-design/plots';
import type { ThroughputPoint } from '../../api/types';
import { localizedMeta, t } from '../../i18n';
import { formatTime } from '../../utils/datetime';
import { EmptyState } from '../common/EmptyState';
import { MetaTag } from '../common/MetaTag';
import { CHART_COLORS } from '../../styles/tokens';

export type ThroughputWindow = '1h' | '6h' | '24h';

export interface ThroughputChartProps {
  data: ThroughputPoint[];
  loading?: boolean;
  window: ThroughputWindow;
  onWindowChange: (window: ThroughputWindow) => void;
  realtime?: boolean;
}

const WINDOW_OPTIONS: { label: string; value: ThroughputWindow }[] = localizedMeta([
  { label: 'dashboard.range.1h', value: '1h' },
  { label: 'dashboard.range.6h', value: '6h' },
  { label: 'dashboard.range.24h', value: '24h' },
]);

function summaryOf(points: ThroughputPoint[], window: ThroughputWindow): string {
  if (points.length === 0) return t('dashboard.throughput.empty');
  const first = points[0];
  const last = points[points.length - 1];
  return t('dashboard.throughput.aria', {
    n: points.length,
    range: t(`dashboard.range.${window}`),
    queuedFrom: first.queued,
    queuedTo: last.queued,
    completedFrom: first.completed,
    completedTo: last.completed,
  });
}

export function ThroughputChart({
  data,
  loading = false,
  window,
  onWindowChange,
  realtime = false,
}: ThroughputChartProps) {
  const chartData = data.map((point) => ({
    time: formatTime(point.ts),
    queued: point.queued,
    completed: point.completed,
  }));

  const config: DualAxesConfig = {
    data: chartData,
    height: 260,
    xField: 'time',
    children: [
      {
        type: 'line',
        data: chartData,
        xField: 'time',
        yField: 'queued',
        axis: { y: { title: t('dashboard.throughput.queued') }, x: { tickCount: 6 } },
        style: { stroke: CHART_COLORS.primary, lineWidth: 2 },
      },
      {
        type: 'area',
        data: chartData,
        xField: 'time',
        yField: 'completed',
        axis: { y: { title: t('dashboard.throughput.completed') }, x: { tickCount: 6 } },
        style: { fill: 'rgba(35, 120, 4, 0.16)', stroke: CHART_COLORS.secondary, lineWidth: 2 },
      },
    ],
  };

  return (
    <Card
      title={t('dashboard.throughput.title')}
      size="small"
      loading={loading}
      extra={
        <Segmented<ThroughputWindow>
          size="small"
          value={window}
          options={WINDOW_OPTIONS}
          onChange={(value) => onWindowChange(value)}
          aria-label={t('dashboard.throughput.windowAria')}
        />
      }
      style={{ height: '100%' }}
    >
      <div className="chart-legend" data-testid="throughput-legend" aria-hidden="true">
        <span className="chart-legend__item">
          <span className="chart-legend__swatch" style={{ background: CHART_COLORS.primary }} />
          {t('dashboard.throughput.queued')}
        </span>
        <span className="chart-legend__item">
          <span className="chart-legend__swatch" style={{ background: CHART_COLORS.secondary }} />
          {t('dashboard.throughput.completed')}
        </span>
      </div>
      {realtime ? (
        <div style={{ marginBottom: 8 }}>
          <MetaTag tone="warning">{t('dashboard.throughput.realtime')}</MetaTag>
        </div>
      ) : null}
      {chartData.length === 0 ? (
        <EmptyState title={t('dashboard.throughput.empty')} />
      ) : (
        <>
          <div
            className="chart-shell"
            role="img"
            aria-label={summaryOf(data, window)}
            data-testid="throughput-chart"
          >
            <DualAxes {...config} />
          </div>
          <table className="visually-hidden" data-testid="throughput-data-table">
            <caption>{t('dashboard.throughput.dataCaption', { range: t(`dashboard.range.${window}`) })}</caption>
            <thead>
              <tr>
                <th scope="col">{t('dashboard.throughput.time')}</th>
                <th scope="col">{t('dashboard.throughput.queued')}</th>
                <th scope="col">{t('dashboard.throughput.completed')}</th>
              </tr>
            </thead>
            <tbody>
              {chartData.map((point) => (
                <tr key={point.time}>
                  <td>{point.time}</td>
                  <td>{point.queued}</td>
                  <td>{point.completed}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      </Card>
  );
}