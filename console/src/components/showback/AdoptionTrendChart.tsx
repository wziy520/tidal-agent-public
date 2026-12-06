import { Card, Typography } from 'antd';
import { Line, type LineConfig } from '@ant-design/plots';
import type { AdoptionTrendPoint } from '../../api/reviewTypes';
import { t } from '../../i18n';
import { CHART_COLORS } from '../../styles/tokens';
import { EmptyState } from '../common/EmptyState';

export interface AdoptionTrendChartProps {
  data: AdoptionTrendPoint[];
  loading?: boolean;
}

/** 采纳率趋势（adopted / (adopted + rejected)）。 */
export function AdoptionTrendChart({ data, loading = false }: AdoptionTrendChartProps) {
  const chartData = data.map((point) => ({
    date: point.date,
    rate: Number((point.adoption_rate * 100).toFixed(1)),
  }));

  const config: LineConfig = {
    data: chartData,
    height: 260,
    xField: 'date',
    yField: 'rate',
    axis: { y: { title: t('showback.trend.axis') }, x: { tickCount: 6 } },
    point: { size: 3 },
    style: { stroke: CHART_COLORS.primary, lineWidth: 2 },
  };

  const from = chartData[0]?.date ?? '—';
  const to = chartData[chartData.length - 1]?.date ?? '—';

  return (
    <Card
      size="small"
      loading={loading}
      title={t('showback.trend.title')}
      data-testid="adoption-trend-chart"
      style={{ height: '100%' }}
    >
      {chartData.length === 0 ? (
        <EmptyState title={t('showback.trend.empty')} />
      ) : (
        <>
          <div
            className="chart-shell"
            role="img"
            aria-label={t('showback.trend.ariaRange', { title: t('showback.trend.title'), from, to })}
            data-testid="adoption-trend-canvas"
          >
            <Line {...config} />
          </div>
          <table className="visually-hidden" data-testid="adoption-trend-data-table">
            <caption>{t('showback.trend.title')}</caption>
            <thead>
              <tr>
                <th scope="col">{t('usage.table.date')}</th>
                <th scope="col">{t('showback.trend.axis')}</th>
              </tr>
            </thead>
            <tbody>
              {chartData.map((point) => (
                <tr key={point.date}>
                  <td>{point.date}</td>
                  <td>{point.rate}%</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {t('showback.kpi.adoptionHint')}
      </Typography.Text>
    </Card>
  );
}