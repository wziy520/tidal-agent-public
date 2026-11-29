import { Card, Typography } from 'antd';
import { Line, type LineConfig } from '@ant-design/plots';
import type { UsageDailyRow } from '../../api/types';
import { t } from '../../i18n';
import { CHART_COLORS } from '../../styles/tokens';
import { EmptyState } from '../common/EmptyState';

export interface UsageTrendChartProps {
  rows: UsageDailyRow[];
  loading?: boolean;
}

interface TrendPoint {
  date: string;
  type: string;
  value: number;
}

export function UsageTrendChart({ rows, loading = false }: UsageTrendChartProps) {
  const inputLabel = t('usage.kpi.tokensIn');
  const outputLabel = t('usage.kpi.tokensOut');
  const series: TrendPoint[] = rows.flatMap((row) => [
    { date: row.date, type: inputLabel, value: row.tokens_in },
    { date: row.date, type: outputLabel, value: row.tokens_out },
  ]);

  const config: LineConfig = {
    data: series,
    height: 280,
    xField: 'date',
    yField: 'value',
    colorField: 'type',
    scale: { color: { range: [CHART_COLORS.primary, CHART_COLORS.warning] } },
    axis: { y: { title: t('usage.trend.axis') }, x: { tickCount: 6 } },
    legend: { color: { position: 'top' } },
  };

  const from = rows[0]?.date;
  const to = rows[rows.length - 1]?.date;

  return (
    <Card
      title={t('usage.trend.title')}
      size="small"
      loading={loading}
      style={{ height: '100%' }}
    >
      {rows.length === 0 ? (
        <EmptyState title={t('usage.trend.empty')} />
      ) : (
        <>
          <div
            className="chart-shell"
            role="img"
            aria-label={t('usage.trend.aria', { from: from ?? '—', to: to ?? '—', n: rows.length })}
            data-testid="usage-trend-chart"
          >
            <Line {...config} />
          </div>
          <table className="visually-hidden" data-testid="usage-trend-data-table">
            <caption>{t('usage.trend.dataCaption')}</caption>
            <thead>
              <tr>
                <th scope="col">{t('usage.table.date')}</th>
                <th scope="col">{inputLabel}</th>
                <th scope="col">{outputLabel}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.date}>
                  <td>{row.date}</td>
                  <td>{row.tokens_in}</td>
                  <td>{row.tokens_out}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {t('usage.trend.hint')}
      </Typography.Text>
    </Card>
  );
}