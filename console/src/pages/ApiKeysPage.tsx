import { useState } from 'react';
import { Alert, Button, Card, Space, Typography } from 'antd';
import type {
  PersonalAccessToken,
  PersonalAccessTokenCreate,
  PersonalAccessTokenIssue,
} from '../api/types';
import { PatCreateForm } from '../components/settings/PatCreateForm';
import { PatSecretModal } from '../components/settings/PatSecretModal';
import { PatTable } from '../components/settings/PatTable';
import { useCreatePat, usePats, useRevokePat } from '../hooks/usePats';
import { t } from '../i18n';
import { notify } from '../utils/notify';

export default function ApiKeysPage() {
  const patsQuery = usePats();
  const createMutation = useCreatePat();
  const revokeMutation = useRevokePat();
  const [issue, setIssue] = useState<PersonalAccessTokenIssue | null>(null);

  const handleCreate = async (payload: PersonalAccessTokenCreate): Promise<void> => {
    const created = await createMutation.mutateAsync(payload);
    setIssue(created);
    notify.success(t('apiKeys.createDone'));
  };

  const handleRevoke = async (pat: PersonalAccessToken): Promise<void> => {
    try {
      await revokeMutation.mutateAsync(pat.id);
      notify.success(t('apiKeys.revokeDone'));
    } catch {
      // API 层已 toast
    }
  };

  return (
    <div>
      <Space direction="vertical" size={4} style={{ marginBottom: 16 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          {t('apiKeys.title')}
        </Typography.Title>
        <Typography.Text type="secondary">{t('apiKeys.subtitle')}</Typography.Text>
      </Space>

      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <Card title={t('apiKeys.createTitle')} size="small">
          <PatCreateForm submitting={createMutation.isPending} onSubmit={handleCreate} />
        </Card>

        <Card
          title={t('apiKeys.listTitle')}
          size="small"
          extra={
            <Button size="small" onClick={() => void patsQuery.refetch()}>
              {t('common.refresh')}
            </Button>
          }
        >
          {patsQuery.isError ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message={t('apiKeys.loadError')}
              action={
                <Button size="small" onClick={() => void patsQuery.refetch()}>
                  {t('common.retry')}
                </Button>
              }
            />
          ) : null}
          {!patsQuery.isLoading && (patsQuery.data ?? []).length === 0 ? (
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 12 }}
              message={t('apiKeys.emptyDescription')}
            />
          ) : null}
          <PatTable
            pats={patsQuery.data ?? []}
            loading={patsQuery.isLoading}
            onRevoke={handleRevoke}
          />
        </Card>
      </Space>

      <PatSecretModal issue={issue} onClose={() => setIssue(null)} />
    </div>
  );
}