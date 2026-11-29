import { useState } from 'react';
import { Alert, Button, Card, Typography } from 'antd';
import type { DistributionRecord } from '../../api/types';
import { useDistributions, useRetryDistribution } from '../../hooks/useDistributions';
import { t } from '../../i18n';
import { notify } from '../../utils/notify';
import { EmptyState } from '../common/EmptyState';
import { DistributionTimeline } from './DistributionTimeline';

export interface DistributionPanelProps {
  taskId: string;
}

export function DistributionPanel({ taskId }: DistributionPanelProps) {
  const query = useDistributions(taskId);
  const retryMutation = useRetryDistribution(taskId);
  const [retryingId, setRetryingId] = useState<string | null>(null);

  const handleRetry = async (record: DistributionRecord): Promise<void> => {
    setRetryingId(record.id);
    try {
      await retryMutation.mutateAsync(record.id);
      notify.success(t('distribution.retryDone'));
    } catch {
      // API 层已 toast
    } finally {
      setRetryingId(null);
    }
  };

  const renderBody = () => {
    if (query.isLoading) {
      return <Typography.Text type="secondary">{t('distribution.loading')}</Typography.Text>;
    }
    if (query.isError) {
      return (
        <Alert
          type="error"
          showIcon
          message={t('distribution.loadError')}
          action={
            <Button size="small" onClick={() => void query.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      );
    }
    const records = query.data ?? [];
    if (records.length === 0) {
      return (
        <EmptyState
          title={t('distribution.empty')}
          description={t('distribution.emptyDescription')}
        />
      );
    }
    return (
      <DistributionTimeline
        records={records}
        retryingId={retryingId}
        onRetry={(record) => void handleRetry(record)}
      />
    );
  };

  return (
    <Card title={t('distribution.cardTitle')} size="small">
      {renderBody()}
    </Card>
  );
}