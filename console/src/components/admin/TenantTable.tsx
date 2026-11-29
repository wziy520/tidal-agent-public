import { Button, Space, Table, Tag, Tooltip, Typography, type TableColumnsType } from 'antd';
import type { Tenant } from '../../api/types';
import { t } from '../../i18n';
import { formatNumber } from '../../utils/format';

export interface TenantTableProps {
  tenants: Tenant[];
  total: number;
  page: number;
  pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
  onEditQuota: (tenant: Tenant) => void;
  canEdit: boolean;
}

export function TenantTable({
  tenants,
  total,
  page,
  pageSize,
  onPageChange,
  onEditQuota,
  canEdit,
}: TenantTableProps) {
  const columns: TableColumnsType<Tenant> = [
    {
      title: t('admin.tenants.name'),
      dataIndex: 'display_name',
      key: 'display_name',
      render: (name: string, tenant) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{name}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {tenant.owner_uid}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: t('admin.tenants.namespace'),
      dataIndex: 'namespace',
      key: 'namespace',
      render: (namespace: string) => <Typography.Text code>{namespace}</Typography.Text>,
    },
    {
      title: t('admin.tenants.kind'),
      dataIndex: 'kind',
      key: 'kind',
      width: 90,
      render: (kind: Tenant['kind']) => (
        <Tag color={kind === 'team' ? 'blue' : kind === 'org_unit' ? 'purple' : 'default'}>
          {t(
            kind === 'team'
              ? 'admin.tenants.kind.team'
              : kind === 'org_unit'
                ? 'admin.tenants.kind.org_unit'
                : 'admin.tenants.kind.employee',
          )}
        </Tag>
      ),
    },
    {
      title: t('admin.tenants.quota'),
      key: 'quota',
      render: (_value, tenant) =>
        t('admin.tenants.quotaSummary', {
          concurrent: tenant.quota.max_concurrent,
          cpu: formatNumber(tenant.quota.daily_cpu_hours),
          tokens: formatNumber(tenant.quota.daily_tokens),
        }),
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 130,
      render: (_value, tenant) => {
        const button = (
          <Button size="small" onClick={() => onEditQuota(tenant)} disabled={!canEdit}>
            {t('admin.tenants.edit')}
          </Button>
        );
        return canEdit ? button : <Tooltip title={t('admin.tenants.readonly')}>{button}</Tooltip>;
      },
    },
  ];

  return (
    <Table<Tenant>
      rowKey="id"
      columns={columns}
      dataSource={tenants}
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