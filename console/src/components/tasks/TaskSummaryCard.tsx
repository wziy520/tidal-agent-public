import { Button, Card, Descriptions, Space, Typography } from 'antd';
import type { Task } from '../../api/types';
import { CANCELABLE_STATES, TASK_TYPE_META } from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';
import { formatNumber } from '../../utils/format';
import { ConfirmButton } from '../common/ConfirmButton';
import { StateTag } from '../common/StateTag';

export interface TaskSummaryCardProps {
  task: Task;
  onCancel: () => void;
  cancelling?: boolean;
}

export function TaskSummaryCard({ task, onCancel, cancelling = false }: TaskSummaryCardProps) {
  const cancelButton = (
    <ConfirmButton
      title={t('task.list.cancelTitle')}
      description={t('task.list.cancelDescription')}
      danger
      onConfirm={onCancel}
    >
      {t('task.detail.cancel')}
    </ConfirmButton>
  );

  return (
    <Card
      title={
        <Space>
          <Typography.Text strong>{task.title}</Typography.Text>
          <StateTag state={task.state} showHint />
        </Space>
      }
      extra={
        CANCELABLE_STATES.has(task.state)
          ? cancelling
            ? <Button loading size="small">{t('common.loading')}</Button>
            : cancelButton
          : undefined
      }
      size="small"
    >
      <Descriptions column={2} size="small" bordered>
        <Descriptions.Item label={t('task.detail.id')}>
          <Typography.Text copyable code>
            {task.id}
          </Typography.Text>
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.type')}>
          {TASK_TYPE_META[task.task_type].label}
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.priority')}>{task.priority}</Descriptions.Item>
        <Descriptions.Item label={t('task.detail.attempts')}>
          {task.attempts}/{task.max_attempts}
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.deadline')}>
          {formatDateTime(task.deadline)}
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.created')}>
          {formatDateTime(task.created_at)}
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.updated')}>
          {formatDateTime(task.updated_at)}
        </Descriptions.Item>
        <Descriptions.Item label={t('task.detail.usage')}>
          {t('task.detail.usageValue', {
            tokens: formatNumber(task.tokens_used),
            cpu: task.cpu_seconds.toFixed(1),
          })}
        </Descriptions.Item>
        {task.checkpoint_uri ? (
          <Descriptions.Item label={t('task.detail.checkpoint')} span={2}>
            {t('task.detail.checkpointValue', { step: task.checkpoint_step, uri: task.checkpoint_uri })}
          </Descriptions.Item>
        ) : null}
        {task.result_uri ? (
          <Descriptions.Item label={t('task.detail.result')} span={2}>
            <Typography.Text copyable>{task.result_uri}</Typography.Text>
          </Descriptions.Item>
        ) : null}
        {task.error ? (
          <Descriptions.Item label={t('task.detail.error')} span={2}>
            <Typography.Text type="danger">{task.error}</Typography.Text>
          </Descriptions.Item>
        ) : null}
      </Descriptions>
    </Card>
  );
}