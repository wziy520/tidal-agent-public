import { useState } from 'react';
import { Alert, Button, Card, Drawer, Space } from 'antd';
import { PlusOutlined } from '@ant-design/icons';
import type { Credential, CredentialCreate } from '../api/types';
import { useAuth } from '../auth/useAuth';
import { CredentialForm } from '../components/credentials/CredentialForm';
import { CredentialTable } from '../components/credentials/CredentialTable';
import { EmptyState } from '../components/common/EmptyState';
import { PageHeader } from '../components/common/PageHeader';
import { TableSkeleton } from '../components/common/TableSkeleton';
import {
  useCredentials,
  useRegisterCredential,
  useRevokeCredential,
} from '../hooks/useCredentials';
import { t } from '../i18n';
import { notify } from '../utils/notify';

export default function CredentialsPage() {
  const { user } = useAuth();
  const credentialsQuery = useCredentials();
  const registerMutation = useRegisterCredential();
  const revokeMutation = useRevokeCredential();
  const [drawerOpen, setDrawerOpen] = useState(false);

  const handleRegister = async (payload: CredentialCreate): Promise<void> => {
    await registerMutation.mutateAsync(payload);
    notify.success(t('credentials.registerDone'));
    setDrawerOpen(false);
  };

  const handleRevoke = async (credential: Credential): Promise<void> => {
    try {
      await revokeMutation.mutateAsync(credential.id);
      notify.success(t('credentials.revokeDone'));
    } catch {
      // API 层已 toast
    }
  };

  const canRevoke = (credential: Credential): boolean =>
    user?.role === 'platform-admin' || credential.owner_uid === user?.uid;

  const credentials = credentialsQuery.data ?? [];
  const showEmpty = !credentialsQuery.isLoading && !credentialsQuery.isError && credentials.length === 0;

  return (
    <div>
      <PageHeader
        title={t('credentials.title')}
        subtitle={t('credentials.subtitle')}
        actions={
          <Button
            type="primary"
            icon={<PlusOutlined />}
            aria-label={t('credentials.openRegister')}
            onClick={() => setDrawerOpen(true)}
          >
            {t('credentials.register')}
          </Button>
        }
      />

      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <Card
          title={t('credentials.listTitle')}
          size="small"
          extra={
            <Button size="small" onClick={() => void credentialsQuery.refetch()}>
              {t('common.refresh')}
            </Button>
          }
        >
          {credentialsQuery.isError ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message={t('credentials.loadError')}
              action={
                <Button size="small" onClick={() => void credentialsQuery.refetch()}>
                  {t('common.retry')}
                </Button>
              }
            />
          ) : null}

          {credentialsQuery.isLoading && credentials.length === 0 ? (
            <TableSkeleton rows={4} label={t('credentials.loading')} />
          ) : showEmpty ? (
            <EmptyState
              title={t('credentials.listEmpty')}
              description={t('credentials.listEmptyDescription')}
              action={
                <Button type="primary" onClick={() => setDrawerOpen(true)}>
                  {t('credentials.register')}
                </Button>
              }
            />
          ) : (
            <CredentialTable
              credentials={credentials}
              loading={credentialsQuery.isLoading}
              canRevoke={canRevoke}
              onRevoke={handleRevoke}
            />
          )}
        </Card>
      </Space>

      <Drawer
        title={t('credentials.registerTitle')}
        open={drawerOpen}
        width="min(560px, 100vw)"
        onClose={() => setDrawerOpen(false)}
        destroyOnClose
      >
        <CredentialForm submitting={registerMutation.isPending} onSubmit={handleRegister} />
      </Drawer>
    </div>
  );
}