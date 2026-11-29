import { Table, Tag, Typography, theme, type TableColumnsType } from 'antd';
import type { IsolationAuditEntry } from '../../api/types';
import { ISOLATION_RESULT_META } from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';

export interface IsolationAuditTableProps {
  entries: IsolationAuditEntry[];
  total: number;
  page: number;
  pageSize: number;
  loading?: boolean;
  onPageChange: (page: number, pageSize: number) => void;
}

const VIOLATION_CLASS = 'isolation-row--violation';

export function IsolationAuditTable({
  entries,
  total,
  page,
  pageSize,
  loading = false,
  onPageChange,
}: IsolationAuditTableProps) {
  const { token } = theme.useToken();

  const columns: TableColumnsType<IsolationAuditEntry> = [
    {
      title: t('isolation.ts'),
      dataIndex: 'ts',
      key: 'ts',
      width: 180,
      render: (value: string) => formatDateTime(value),
    },
    { title: t('isolation.owner'), dataIndex: 'owner_uid', key: 'owner_uid', width: 150 },
    {
      title: t('isolation.credential'),
      dataIndex: 'credential_id',
      key: 'credential_id',
      width: 140,
    },
    { title: t('isolation.host'), dataIndex: 'host', key: 'host', width: 180 },
    {
      title: t('isolation.scope'),
      dataIndex: 'scope',
      key: 'scope',
      render: (value: string) => (
        <Typography.Text code style={{ fontSize: 12 }}>
          {value}
        </Typography.Text>
      ),
    },
    {
      title: t('isolation.verified'),
      dataIndex: 'owner_bind_verified',
      key: 'owner_bind_verified',
      width: 130,
      render: (verified: boolean) =>
        verified ? (
          <Tag color="success">{t('isolation.verifiedTrue')}</Tag>
        ) : (
          <Tag color="error">{t('isolation.verifiedFalse')}</Tag>
        ),
    },
    {
      title: t('isolation.result'),
      dataIndex: 'result',
      key: 'result',
      width: 120,
      render: (result: IsolationAuditEntry['result']) => {
        const meta = ISOLATION_RESULT_META[result];
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
  ];

  return (
    <div data-testid="isolation-audit">
      <Table<IsolationAuditEntry>
        rowKey="id"
        size="small"
        loading={loading}
        columns={columns}
        dataSource={entries}
        rowClassName={(record) => (record.owner_bind_verified ? '' : VIOLATION_CLASS)}
        onRow={(record) =>
          record.owner_bind_verified
            ? {}
            : {
                style: {
                  background: token.colorErrorBg,
                  borderInlineStart: `3px solid ${token.colorError}`,
                },
              }
        }
        locale={{ emptyText: t('isolation.empty') }}
        pagination={{
          current: page,
          pageSize,
          total,
          onChange: onPageChange,
          showTotal: (value) => t('common.total', { total: value }),
        }}
      />
    </div>
  );
}