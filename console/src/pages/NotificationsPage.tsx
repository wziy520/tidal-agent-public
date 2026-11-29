import { Alert, Button, Card, Space, Typography } from 'antd';
import type { NotificationPreferenceUpdate } from '../api/types';
import { EmptyState } from '../components/common/EmptyState';
import { PageSkeleton } from '../components/common/PageSkeleton';
import { NotificationPreferenceForm } from '../components/notifications/NotificationPreferenceForm';
import {
  useNotificationPreferences,
  useUpdateNotificationPreferences,
} from '../hooks/useNotifications';
import { t } from '../i18n';
import { notify } from '../utils/notify';

export default function NotificationsPage() {
  const preferenceQuery = useNotificationPreferences();
  const updateMutation = useUpdateNotificationPreferences();

  const handleSave = async (payload: NotificationPreferenceUpdate): Promise<void> => {
    try {
      await updateMutation.mutateAsync(payload);
      notify.success(t('notifications.saved'));
    } catch {
      // API 层已 toast
    }
  };

  const renderBody = () => {
    if (preferenceQuery.isLoading) return <PageSkeleton />;
    if (preferenceQuery.isError) {
      return (
        <EmptyState
          title={t('notifications.loadError')}
          action={
            <Button type="primary" onClick={() => void preferenceQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      );
    }
    if (!preferenceQuery.data) {
      return <Alert type="warning" showIcon message={t('notifications.loadError')} />;
    }
    return (
      <NotificationPreferenceForm
        preference={preferenceQuery.data}
        saving={updateMutation.isPending}
        onSave={handleSave}
      />
    );
  };

  return (
    <div>
      <Space direction="vertical" size={4} style={{ marginBottom: 16 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          {t('notifications.title')}
        </Typography.Title>
        <Typography.Text type="secondary">{t('notifications.subtitle')}</Typography.Text>
      </Space>
      <Card size="small">{renderBody()}</Card>
    </div>
  );
}