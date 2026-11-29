import { useState } from 'react';
import { Alert, Button, Space } from 'antd';
import type { Tenant, TenantQuota } from '../api/types';
import { useAuth } from '../auth/useAuth';
import { QuotaEditor } from '../components/admin/QuotaEditor';
import { TenantTable } from '../components/admin/TenantTable';
import { useTenants, useUpdateQuota } from '../hooks/useAdmin';
import { t } from '../i18n';
import { notify } from '../utils/notify';

export default function TenantAdminPage() {
  const { user } = useAuth();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [editing, setEditing] = useState<Tenant | null>(null);
  const tenantsQuery = useTenants(page, pageSize);
  const updateQuota = useUpdateQuota();
  const canEdit = user?.role === 'platform-admin';

  const handleSubmit = async (quota: TenantQuota): Promise<void> => {
    if (!editing) return;
    try {
      await updateQuota.mutateAsync({ tenantId: editing.id, quota });
      notify.success(t('admin.quota.saved'));
      setEditing(null);
    } catch {
      // API 层已 toast，保持弹窗以便修正
    }
  };

  return (
    <div>
      {tenantsQuery.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('notify.requestFailed')}
          action={
            <Button size="small" onClick={() => void tenantsQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
          style={{ marginBottom: 12 }}
        />
      ) : null}
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        <TenantTable
          tenants={tenantsQuery.data?.items ?? []}
          total={tenantsQuery.data?.meta.total ?? 0}
          page={page}
          pageSize={pageSize}
          onPageChange={(nextPage, nextSize) => {
            setPage(nextPage);
            setPageSize(nextSize);
          }}
          onEditQuota={(tenant) => setEditing(tenant)}
          canEdit={canEdit}
        />
      </Space>
      <QuotaEditor
        tenant={editing}
        open={editing !== null}
        submitting={updateQuota.isPending}
        onCancel={() => setEditing(null)}
        onSubmit={handleSubmit}
      />
    </div>
  );
}