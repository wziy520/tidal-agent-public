import { Card, Descriptions, Skeleton, Typography } from 'antd';
import { useQueuePosition } from '../../hooks/useTask';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';

export interface TaskQueuePositionProps {
  taskId: string;
  enabled: boolean;
}

export function TaskQueuePosition({ taskId, enabled }: TaskQueuePositionProps) {
  const query = useQueuePosition(taskId, enabled);
  if (!enabled) return null;
  if (query.isLoading) return <Skeleton active paragraph={{ rows: 1 }} />;
  if (query.isError || !query.data) {
    return <Typography.Text type="secondary">{t('queue.loadError')}</Typography.Text>;
  }
  return (
    <Card size="small" title={t('queue.title')}>
      <Descriptions column={1} size="small">
        <Descriptions.Item label={t('task.detail.tenantPosition')}>
          {t('queue.position', { n: query.data.position })}
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.globalPositionLabel')}>
          {t('queue.globalPosition', { n: query.data.global_position })}
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.etaLabel')}>
          {t('queue.eta', { time: formatDateTime(query.data.estimated_window_start) })}
        </Descriptions.Item>
      </Descriptions>
    </Card>
  );
}