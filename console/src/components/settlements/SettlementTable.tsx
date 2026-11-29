import type { ReactNode } from 'react';
import { Button, Space, Table, Typography, type TableColumnsType } from 'antd';
import { SETTLEMENT_STATE_META, type Role, type SettlementRecord } from '../../api/types';
import { t } from '../../i18n';
import { formatCurrency, formatNumber } from '../../utils/format';
import { EmptyState } from '../common/EmptyState';
import { PresetMetaTag } from '../common/MetaTag';
import { TableSkeleton } from '../common/TableSkeleton';

export interface SettlementTableProps {
  settlements: SettlementRecord[];
  role: Role;
  loading?: boolean;
  actingKey?: string | null;
  onConfirm: (record: SettlementRecord) => void;
  onSettle: (record: SettlementRecord) => void;
  onDispute: (record: SettlementRecord) => void;
  renderDetail?: (record: SettlementRecord) => ReactNode;
}

function actionKey(record: SettlementRecord, action: string): string {
  return `${record.id}:${action}`;
}

/**
 * 结算状态机与角色守卫（D-016）：
 * tenant-admin → confirm(pending) / dispute(pending|confirmed)；
 * platform-admin → settle(confirmed)；generate 在页面级守卫。
 */
export function SettlementTable({
  settlements,
  role,
  loading = false,
  actingKey,
  onConfirm,
  onSettle,
  onDispute,
  renderDetail,
}: SettlementTableProps) {
  const columns: TableColumnsType<SettlementRecord> = [
    {
      title: t('settlements.period'),
      dataIndex: 'period',
      key: 'period',
      width: 110,
      render: (period: string) => <Typography.Text strong>{period}</Typography.Text>,
    },
    {
      title: t('settlements.tenant'),
      dataIndex: 'tenant_id',
      key: 'tenant_id',
      width: 150,
      render: (tenantId: string) => (
        <Typography.Text ellipsis={{ tooltip: tenantId }} style={{ maxWidth: 140 }}>
          {tenantId}
        </Typography.Text>
      ),
    },
    {
      title: t('settlements.taskCount'),
      dataIndex: 'task_count',
      key: 'task_count',
      width: 100,
      responsive: ['sm'],
      render: (count: number) => formatNumber(count),
    },
    {
      title: t('settlements.cpuHours'),
      dataIndex: 'cpu_hours',
      key: 'cpu_hours',
      width: 110,
      responsive: ['md'],
      render: (value: number) => formatNumber(Number(value.toFixed(1))),
    },
    {
      title: t('settlements.tokens'),
      dataIndex: 'tokens',
      key: 'tokens',
      width: 120,
      responsive: ['lg'],
      render: (value: number) => formatNumber(value),
    },
    {
      title: t('settlements.amount'),
      key: 'amount',
      width: 130,
      render: (_value, record) => formatCurrency(record.amount, record.currency),
    },
    {
      title: t('settlements.state'),
      dataIndex: 'state',
      key: 'state',
      width: 110,
      render: (state: SettlementRecord['state']) => (
        <PresetMetaTag color={SETTLEMENT_STATE_META[state].color}>
          {SETTLEMENT_STATE_META[state].label}
        </PresetMetaTag>
      ),
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 200,
      render: (_value, record) => {
        const actions: ReactNode[] = [];
        if (
          role === 'tenant-admin' &&
          (record.state === 'pending' || record.state === 'disputed')
        ) {
          actions.push(
            <Button
              key="confirm"
              size="small"
              type="primary"
              loading={actingKey === actionKey(record, 'confirm')}
              onClick={() => onConfirm(record)}
            >
              {t('settlements.confirm')}
            </Button>,
          );
        }
        if (role === 'tenant-admin' && (record.state === 'pending' || record.state === 'confirmed')) {
          actions.push(
            <Button
              key="dispute"
              size="small"
              danger
              loading={actingKey === actionKey(record, 'dispute')}
              onClick={() => onDispute(record)}
            >
              {t('settlements.dispute')}
            </Button>,
          );
        }
        if (role === 'platform-admin' && record.state === 'confirmed') {
          actions.push(
            <Button
              key="settle"
              size="small"
              type="primary"
              loading={actingKey === actionKey(record, 'settle')}
              onClick={() => onSettle(record)}
            >
              {t('settlements.settle')}
            </Button>,
          );
        }
        if (actions.length === 0) {
          return <Typography.Text type="secondary">{t('common.none')}</Typography.Text>;
        }
        return <Space size={8}>{actions}</Space>;
      },
    },
  ];

  if (loading && settlements.length === 0) {
    return <TableSkeleton rows={4} label={t('settlements.loading')} />;
  }

  return (
    <Table<SettlementRecord>
      rowKey="id"
      size="small"
      columns={columns}
      dataSource={settlements}
      loading={loading}
      pagination={false}
      scroll={{ x: 900 }}
      locale={{
        emptyText: (
          <EmptyState title={t('settlements.empty')} description={t('settlements.emptyDescription')} />
        ),
      }}
      expandable={
        renderDetail
          ? {
              expandedRowRender: (record) => renderDetail(record),
              rowExpandable: () => true,
            }
          : undefined
      }
    />
  );
}