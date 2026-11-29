import { Card, Table, Tag, type TableColumnsType } from 'antd';
import type { UsageDailyRow } from '../../api/types';
import { t } from '../../i18n';
import { formatCurrency, formatNumber, formatPercent } from '../../utils/format';
import { EmptyState } from '../common/EmptyState';

export interface UsageDailyTableProps {
  rows: UsageDailyRow[];
  loading?: boolean;
}

export function UsageDailyTable({ rows, loading = false }: UsageDailyTableProps) {
  const columns: TableColumnsType<UsageDailyRow> = [
    { title: t('usage.table.date'), dataIndex: 'date', key: 'date', width: 120 },
    {
      title: t('usage.table.tasks'),
      dataIndex: 'task_count',
      key: 'task_count',
      width: 90,
      render: (value: number) => formatNumber(value),
    },
    {
      title: t('usage.table.successRate'),
      dataIndex: 'success_rate',
      key: 'success_rate',
      width: 110,
      render: (value: number) => (
        <Tag color={value >= 0.95 ? 'green' : value >= 0.8 ? 'gold' : 'red'}>
          {formatPercent(value, 1)}
        </Tag>
      ),
    },
    {
      title: t('usage.kpi.tokensIn'),
      dataIndex: 'tokens_in',
      key: 'tokens_in',
      render: (value: number) => formatNumber(value),
    },
    {
      title: t('usage.kpi.tokensOut'),
      dataIndex: 'tokens_out',
      key: 'tokens_out',
      render: (value: number) => formatNumber(value),
    },
    {
      title: t('usage.kpi.cpuHours'),
      dataIndex: 'cpu_hours',
      key: 'cpu_hours',
      render: (value: number) => value.toFixed(2),
    },
    {
      title: t('usage.kpi.cost'),
      dataIndex: 'cost_estimate',
      key: 'cost_estimate',
      render: (value: number) => formatCurrency(value),
    },
  ];

  return (
    <Card title={t('usage.table.title')} size="small">
      {rows.length === 0 ? (
        <EmptyState title={t('usage.table.empty')} />
      ) : (
        <Table<UsageDailyRow>
          rowKey={(row) => `${row.tenant_id}:${row.date}`}
          size="small"
          loading={loading}
          columns={columns}
          dataSource={rows}
          pagination={false}
        />
      )}
    </Card>
  );
}