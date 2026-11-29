import { Alert, Card, Progress, Radio, Space, Table, Typography, type TableColumnsType } from 'antd';
import type { TenantUsageRow } from '../../api/types';
import { t } from '../../i18n';
import { formatNumber } from '../../utils/format';
import { EmptyState } from '../common/EmptyState';

export type UsageMetric = 'cpu_hours' | 'tokens';

export interface TenantUsageTopProps {
  rows: TenantUsageRow[];
  metric: UsageMetric;
  onMetricChange: (metric: UsageMetric) => void;
  loading?: boolean;
  forbidden?: boolean;
}

interface UsageTableRow extends TenantUsageRow {
  share: number;
  rank: number;
}

export function TenantUsageTop({
  rows,
  metric,
  onMetricChange,
  loading = false,
  forbidden = false,
}: TenantUsageTopProps) {
  const sorted = [...rows].sort((a, b) => b[metric] - a[metric]);
  const total = sorted.reduce((sum, row) => sum + row[metric], 0);
  const tableRows: UsageTableRow[] = sorted.map((row, index) => ({
    ...row,
    rank: index + 1,
    share: total > 0 ? row[metric] / total : 0,
  }));

  const columns: TableColumnsType<UsageTableRow> = [
    { title: '#', dataIndex: 'rank', key: 'rank', width: 50 },
    {
      title: t('dashboard.usage.tenant'),
      dataIndex: 'display_name',
      key: 'display_name',
      render: (name: string) => <Typography.Text strong>{name}</Typography.Text>,
    },
    {
      title: t('dashboard.usage.tasks'),
      dataIndex: 'tasks',
      key: 'tasks',
      width: 100,
      render: (value: number) => formatNumber(value),
    },
    {
      title: t('dashboard.usage.usage'),
      key: 'usage',
      width: 140,
      render: (_value, row) =>
        metric === 'cpu_hours' ? `${formatNumber(Math.round(row.cpu_hours))} CPU·h` : formatNumber(row.tokens),
    },
    {
      title: t('dashboard.usage.share'),
      key: 'share',
      width: 180,
      render: (_value, row) => (
        <Progress
          percent={Math.round(row.share * 100)}
          size="small"
          showInfo={false}
          aria-label={t('dashboard.usage.shareAria', {
            name: row.display_name,
            percent: Math.round(row.share * 100),
          })}
        />
      ),
    },
  ];

  return (
    <Card
      title={t('dashboard.usage.title')}
      size="small"
      loading={loading}
      extra={
        <Radio.Group
          size="small"
          value={metric}
          onChange={(event) => onMetricChange(event.target.value as UsageMetric)}
          optionType="button"
          options={[
            { label: t('dashboard.usage.metric.cpu'), value: 'cpu_hours' },
            { label: t('dashboard.usage.metric.tokens'), value: 'tokens' },
          ]}
        />
      }
    >
      {forbidden ? (
        <Alert type="info" showIcon message={t('dashboard.usage.forbidden')} />
      ) : tableRows.length === 0 ? (
        <EmptyState title={t('dashboard.usage.empty')} />
      ) : (
        <Space direction="vertical" style={{ width: '100%' }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {t(metric === 'cpu_hours' ? 'dashboard.usage.sortedCpu' : 'dashboard.usage.sortedTokens', {
              n: tableRows.length,
            })}
          </Typography.Text>
          <Table<UsageTableRow>
            rowKey="tenant_id"
            size="small"
            columns={columns}
            dataSource={tableRows}
            pagination={false}
            scroll={{ x: 640 }}
          />
        </Space>
      )}
    </Card>
  );
}