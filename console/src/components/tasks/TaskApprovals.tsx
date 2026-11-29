import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Alert, Button, Card, Space, Tag, Typography } from 'antd';
import * as approvalsApi from '../../api/approvals';
import type { TaskApproval } from '../../api/approvals';
import { dayjs, t } from '../../i18n';
import { notify } from '../../utils/notify';

const STATE_COLOR: Record<TaskApproval['state'], string> = {
  pending: 'gold',
  approved: 'green',
  rejected: 'red',
};

export interface TaskApprovalsProps {
  taskId: string;
  enabled?: boolean;
}

/** 审批门签署面板：任务详情页内联展示，approver 可直接签署。 */
export function TaskApprovals({ taskId, enabled = true }: TaskApprovalsProps) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ['task-approvals', taskId],
    queryFn: () => approvalsApi.list(taskId),
    enabled: enabled && Boolean(taskId),
  });

  const invalidate = (): void => {
    void queryClient.invalidateQueries({ queryKey: ['task-approvals', taskId] });
  };

  const approveMutation = useMutation({
    mutationFn: (approvalId: string) => approvalsApi.approve(taskId, approvalId),
    onSuccess: () => {
      notify.success(t('approval.approved'));
      invalidate();
    },
  });
  const rejectMutation = useMutation({
    mutationFn: (approvalId: string) => approvalsApi.reject(taskId, approvalId),
    onSuccess: () => {
      notify.success(t('approval.rejected'));
      invalidate();
    },
  });

  const records = query.data ?? [];
  if (!enabled || query.isError || records.length === 0) return null;

  return (
    <Card
      title={t('approval.title')}
      size="small"
      data-testid="task-approvals"
    >
      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        <Alert
          type="info"
          showIcon
          message={t('approval.hint')}
        />
        {records.map((record) => (
          <Space
            key={record.approval_id}
            direction="vertical"
            size={6}
            style={{ width: '100%' }}
          >
            <Space wrap size={8}>
              <Typography.Text strong>{record.action}</Typography.Text>
              <Tag color={STATE_COLOR[record.state]}>{record.state}</Tag>
              <Tag>{record.policy}</Tag>
              <Typography.Text type="secondary">
                {t('approval.signatures', {
                  approved: record.approved_by.length,
                  required: record.required,
                })}
              </Typography.Text>
              <Typography.Text type="secondary">
                {t('approval.expires')}:{' '}
                {dayjs(record.expires_at).format('YYYY-MM-DD HH:mm')}
              </Typography.Text>
            </Space>
            {record.note ? (
              <Typography.Text type="secondary">{record.note}</Typography.Text>
            ) : null}
            <Space wrap size={4}>
              <Typography.Text type="secondary">
                {t('approval.approvers')}:
              </Typography.Text>
              {record.approvers.map((uid) => (
                <Tag
                  key={uid}
                  color={record.approved_by.includes(uid) ? 'green' : 'default'}
                >
                  {uid}
                </Tag>
              ))}
            </Space>
            <Space>
              {record.can_sign ? (
                <>
                  <Button
                    type="primary"
                    size="small"
                    loading={approveMutation.isPending}
                    onClick={() => approveMutation.mutate(record.approval_id)}
                  >
                    {t('approval.sign')}
                  </Button>
                  <Button
                    danger
                    size="small"
                    loading={rejectMutation.isPending}
                    onClick={() => rejectMutation.mutate(record.approval_id)}
                  >
                    {t('approval.reject')}
                  </Button>
                </>
              ) : record.signed_by_me ? (
                <Tag color="green">{t('approval.signedByMe')}</Tag>
              ) : record.state === 'pending' ? (
                <Typography.Text type="secondary">
                  {t('approval.notYourTurn')}
                </Typography.Text>
              ) : null}
            </Space>
          </Space>
        ))}
      </Space>
    </Card>
  );
}