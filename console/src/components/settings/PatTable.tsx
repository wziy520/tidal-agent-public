import { Space, Table, Tag, Typography, type TableColumnsType } from 'antd';
import {
  PAT_SCOPE_META,
  PAT_STATUS_META,
  patStatus,
  type PersonalAccessToken,
} from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';
import { ConfirmButton } from '../common/ConfirmButton';
import { RelativeTime } from '../common/RelativeTime';

export interface PatTableProps {
  pats: PersonalAccessToken[];
  loading?: boolean;
  onRevoke: (pat: PersonalAccessToken) => void | Promise<void>;
}

/** PAT 元数据列表：任何时候都不渲染 token_hash 或明文。 */
export function PatTable({ pats, loading = false, onRevoke }: PatTableProps) {
  const columns: TableColumnsType<PersonalAccessToken> = [
    {
      title: t('apiKeys.columnName'),
      dataIndex: 'name',
      key: 'name',
      width: 180,
      render: (name: string, pat) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{name}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {pat.id}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: t('apiKeys.columnScopes'),
      dataIndex: 'scopes',
      key: 'scopes',
      render: (scopes: PersonalAccessToken['scopes']) => (
        <Space size={4} wrap>
          {scopes.map((scope) => (
            <Tag key={scope} color="blue">
              {PAT_SCOPE_META[scope]?.label ?? scope}
            </Tag>
          ))}
        </Space>
      ),
    },
    {
      title: t('apiKeys.columnExpiry'),
      dataIndex: 'expires_at',
      key: 'expires_at',
      width: 170,
      render: (value: string | null) =>
        value ? formatDateTime(value) : <Typography.Text type="secondary">{t('apiKeys.neverExpires')}</Typography.Text>,
    },
    {
      title: t('apiKeys.columnLastUsed'),
      dataIndex: 'last_used_at',
      key: 'last_used_at',
      width: 130,
      render: (value: string | null) =>
        value ? <RelativeTime value={value} /> : <Typography.Text type="secondary">{t('apiKeys.never')}</Typography.Text>,
    },
    {
      title: t('apiKeys.columnStatus'),
      key: 'status',
      width: 100,
      render: (_value, pat) => {
        const status = patStatus(pat);
        const meta = PAT_STATUS_META[status];
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: t('apiKeys.columnCreated'),
      dataIndex: 'created_at',
      key: 'created_at',
      width: 130,
      render: (value: string) => <RelativeTime value={value} />,
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 100,
      render: (_value, pat) =>
        patStatus(pat) === 'active' ? (
          <ConfirmButton
            title={t('apiKeys.revokeTitle')}
            description={t('apiKeys.revokeDescription')}
            danger
            onConfirm={() => onRevoke(pat)}
          >
            {t('apiKeys.revoke')}
          </ConfirmButton>
        ) : (
          <Typography.Text type="secondary">{t('common.none')}</Typography.Text>
        ),
    },
  ];

  return (
    <Table<PersonalAccessToken>
      rowKey="id"
      size="small"
      columns={columns}
      dataSource={pats}
      loading={loading}
      pagination={false}
      scroll={{ x: 1080 }}
      locale={{ emptyText: t('apiKeys.empty') }}
    />
  );
}