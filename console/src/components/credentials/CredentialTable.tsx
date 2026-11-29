import { Space, Table, Typography, type TableColumnsType } from 'antd';
import {
  CREDENTIAL_PURPOSE_META,
  CREDENTIAL_STATUS_META,
  type Credential,
} from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';
import { ConfirmButton } from '../common/ConfirmButton';
import { EmptyState } from '../common/EmptyState';
import { MetaTag, PresetMetaTag } from '../common/MetaTag';
import { RelativeTime } from '../common/RelativeTime';
import { TableSkeleton } from '../common/TableSkeleton';

export interface CredentialTableProps {
  credentials: Credential[];
  loading?: boolean;
  canRevoke?: (credential: Credential) => boolean;
  onRevoke: (credential: Credential) => void | Promise<void>;
}

function textValue(value: unknown): string | null {
  return typeof value === 'string' && value.trim().length > 0 ? value : null;
}

function ScopeCell({ scope }: { scope: Record<string, unknown> }) {
  const repo = textValue(scope.repo);
  const branch = textValue(scope.branch);
  if (repo || branch) {
    return (
      <Space direction="vertical" size={0}>
        {repo ? <Typography.Text>{repo}</Typography.Text> : null}
        {branch ? (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            @{branch}
          </Typography.Text>
        ) : null}
      </Space>
    );
  }
  const entries = Object.entries(scope).filter(([, value]) => textValue(value));
  if (entries.length === 0) return <Typography.Text type="secondary">{t('common.none')}</Typography.Text>;
  return (
    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
      {entries.map(([key, value]) => `${key}: ${String(value)}`).join(' · ')}
    </Typography.Text>
  );
}

/** 仅元数据列表：类型刻意不含 ciphertext，组件也不渲染任何密钥字段。 */
export function CredentialTable({
  credentials,
  loading = false,
  canRevoke = () => true,
  onRevoke,
}: CredentialTableProps) {
  const columns: TableColumnsType<Credential> = [
    {
      title: t('credentials.hostColumn'),
      dataIndex: 'host',
      key: 'host',
      render: (host: string, credential) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{host}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {t('credentials.expires')}：{formatDateTime(credential.expires_at)}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: t('credentials.purposeColumn'),
      dataIndex: 'purpose',
      key: 'purpose',
      width: 130,
      render: (purpose: Credential['purpose']) => (
        <MetaTag tone={purpose.startsWith('git') ? 'info' : 'accent'}>
          {CREDENTIAL_PURPOSE_META[purpose].label}
        </MetaTag>
      ),
    },
    {
      title: t('credentials.scopeColumn'),
      key: 'scope',
      render: (_value, credential) => <ScopeCell scope={credential.scope} />,
    },
    {
      title: t('credentials.statusColumn'),
      dataIndex: 'status',
      key: 'status',
      width: 100,
      render: (status: Credential['status']) => (
        <PresetMetaTag color={CREDENTIAL_STATUS_META[status].color}>
          {CREDENTIAL_STATUS_META[status].label}
        </PresetMetaTag>
      ),
    },
    {
      title: t('credentials.lastUsed'),
      dataIndex: 'last_used_at',
      key: 'last_used_at',
      width: 140,
      responsive: ['lg'],
      render: (value: string | null) => <RelativeTime value={value} />,
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 110,
      render: (_value, credential) => {
        if (credential.status !== 'active' || !canRevoke(credential)) {
          return <Typography.Text type="secondary">{t('common.none')}</Typography.Text>;
        }
        return (
          <ConfirmButton
            title={t('credentials.revokeTitle')}
            description={t('credentials.revokeDescription')}
            danger
            onConfirm={() => onRevoke(credential)}
          >
            {t('credentials.revoke')}
          </ConfirmButton>
        );
      },
    },
  ];

  if (loading && credentials.length === 0) {
    return <TableSkeleton rows={4} label={t('credentials.loading')} />;
  }

  return (
    <Table<Credential>
      rowKey="id"
      size="small"
      columns={columns}
      dataSource={credentials}
      loading={loading}
      pagination={false}
      scroll={{ x: 720 }}
      locale={{
        emptyText: (
          <EmptyState
            title={t('credentials.listEmpty')}
            description={t('credentials.listEmptyDescription')}
          />
        ),
      }}
    />
  );
}