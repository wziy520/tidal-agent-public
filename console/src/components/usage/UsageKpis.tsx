import { Card, Col, Row, Statistic } from 'antd';
import type { UsageDailyRow } from '../../api/types';
import { t } from '../../i18n';
import { formatCurrency, formatNumber } from '../../utils/format';

export interface UsageKpisProps {
  rows: UsageDailyRow[];
  loading?: boolean;
}

export function UsageKpis({ rows, loading = false }: UsageKpisProps) {
  const totals = rows.reduce(
    (accumulator, row) => ({
      tokens_in: accumulator.tokens_in + row.tokens_in,
      tokens_out: accumulator.tokens_out + row.tokens_out,
      cpu_hours: accumulator.cpu_hours + row.cpu_hours,
      task_count: accumulator.task_count + row.task_count,
      cost: accumulator.cost + row.cost_estimate,
    }),
    { tokens_in: 0, tokens_out: 0, cpu_hours: 0, task_count: 0, cost: 0 },
  );

  const cards = [
    { key: 'tokens-in', title: t('usage.kpi.tokensIn'), value: formatNumber(totals.tokens_in) },
    { key: 'tokens-out', title: t('usage.kpi.tokensOut'), value: formatNumber(totals.tokens_out) },
    { key: 'cpu-hours', title: t('usage.kpi.cpuHours'), value: totals.cpu_hours.toFixed(2) },
    { key: 'tasks', title: t('usage.kpi.tasks'), value: formatNumber(totals.task_count) },
    { key: 'cost', title: t('usage.kpi.cost'), value: formatCurrency(totals.cost) },
  ];

  return (
    <Row gutter={[16, 16]}>
      {cards.map((card) => (
        <Col key={card.key} xs={12} md={8} xl={4}>
          <Card size="small" loading={loading}>
            <div data-testid={`usage-kpi-${card.key}`}>
              <Statistic title={card.title} value={card.value} />
            </div>
          </Card>
        </Col>
      ))}
      <Col xs={12} md={8} xl={4}>
        <Card size="small" loading={loading}>
          <div data-testid="usage-kpi-days">
            <Statistic
              title={t('usage.kpi.range')}
              value={rows.length}
              suffix={t('usage.kpi.days')}
            />
          </div>
        </Card>
      </Col>
    </Row>
  );
}