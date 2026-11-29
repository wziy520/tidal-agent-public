import { Table, Typography, type TableColumnsType } from 'antd';
import type { AuditEntry } from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';

export interface AuditTableProps {
  entries: AuditEntry[];
  total: number;
  page: number;
  pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
}

export function AuditTable({ entries, total, page, pageSize, onPageChange }: AuditTableProps) {
  const columns: TableColumnsType<AuditEntry> = [
    {
      title: t('admin.audit.time'),
      dataIndex: 'ts',
      key: 'ts',
      width: 180,
      render: (value: string) => formatDateTime(value),
    },
    { title: t('admin.audit.tenant'), dataIndex: 'tenant_id', key: 'tenant_id', width: 140 },
    { title: t('admin.audit.actor'), dataIndex: 'actor', key: 'actor', width: 150 },
    { title: t('admin.audit.action'), dataIndex: 'action', key: 'action', width: 180 },
    {
      title: t('admin.audit.target'),
      key: 'target',
      render: (_value, entry) =>
        entry.resource_id
          ? `${entry.resource_type}:${entry.resource_id}`
          : entry.resource_type,
    },
    {
      title: t('admin.audit.hash'),
      dataIndex: 'hash',
      key: 'hash',
      width: 160,
      render: (hash: string) => (
        <Typography.Text type="secondary" title={hash} style={{ fontSize: 12 }}>
          {hash.slice(0, 12)}…
        </Typography.Text>
      ),
    },
  ];

  return (
    <Table<AuditEntry>
      rowKey={(entry) => `${entry.seq}:${entry.hash}`}
      size="small"
      columns={columns}
      dataSource={entries}
      pagination={{
        current: page,
        pageSize,
        total,
        onChange: onPageChange,
        showTotal: (value) => t('common.total', { total: value }),
      }}
    />
  );
}