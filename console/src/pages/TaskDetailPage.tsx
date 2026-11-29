import { Alert, Button, Card, Col, Row, Space, Typography } from 'antd';
import { ArrowLeftOutlined, ReloadOutlined } from '@ant-design/icons';
import { PageHeader } from '../components/common/PageHeader';
import { useNavigate, useParams } from 'react-router-dom';
import { ApiError } from '../api/client';
import * as tasksApi from '../api/tasks';
import { TERMINAL_STATES, type Artifact } from '../api/types';
import { reviewStateMeta } from '../api/reviewTypes';
import { EmptyState } from '../components/common/EmptyState';
import { PresetMetaTag } from '../components/common/MetaTag';
import { PageSkeleton } from '../components/common/PageSkeleton';
import { DistributionPanel } from '../components/distributions/DistributionPanel';
import { TaskApprovals } from '../components/tasks/TaskApprovals';
import { TaskArtifactList } from '../components/tasks/TaskArtifactList';
import { TaskLogViewer } from '../components/tasks/TaskLogViewer';
import { TaskQueuePosition } from '../components/tasks/TaskQueuePosition';
import { TaskStateTimeline } from '../components/tasks/TaskStateTimeline';
import { TaskSummaryCard } from '../components/tasks/TaskSummaryCard';
import { useCancelTask } from '../hooks/useTasks';
import { useTask, useTaskArtifacts, useTaskEvents } from '../hooks/useTask';
import { t } from '../i18n';
import { copyText } from '../utils/clipboard';
import { notify } from '../utils/notify';

export default function TaskDetailPage() {
  const { id = '' } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const taskQuery = useTask(id);
  const task = taskQuery.data;
  const active = task ? !TERMINAL_STATES.has(task.state) : false;
  const eventsQuery = useTaskEvents(id, active);
  const artifactsQuery = useTaskArtifacts(id, Boolean(task));
  const cancelMutation = useCancelTask();

  const handleCancel = async (): Promise<void> => {
    try {
      await cancelMutation.mutateAsync(id);
      notify.success(t('task.detail.cancelDone'));
    } catch {
      // API 层已 toast，保留页面
    }
  };

  const handleDownload = async (artifact: Artifact): Promise<void> => {
    try {
      const url = await tasksApi.requestArtifactUrl(id, artifact);
      if (/^https?:\/\//i.test(url)) {
        window.open(url, '_blank', 'noopener,noreferrer');
        return;
      }
      // Degraded mode: no object-store credentials, so the API returned the
      // raw s3:// URI. Browsers cannot open it; let the user copy it instead.
      await copyText(url);
      notify.success(t('artifacts.linkCopied'));
    } catch {
      notify.error(t('artifacts.downloadFailed'));
    }
  };

  if (taskQuery.isLoading) return <PageSkeleton />;

  if (taskQuery.isError) {
    const error = taskQuery.error;
    const notFound = error instanceof ApiError && error.status === 404;
    return (
      <EmptyState
        title={notFound ? t('task.detail.notFound') : t('task.list.loadError')}
        description={notFound ? t('task.detail.notFoundDescription') : undefined}
        action={
          <Space>
            <Button onClick={() => navigate('/tasks')}>{t('common.back')}</Button>
            {notFound ? null : (
              <Button type="primary" onClick={() => void taskQuery.refetch()}>
                {t('common.retry')}
              </Button>
            )}
          </Space>
        }
      />
    );
  }

  if (!task) return <EmptyState title={t('task.detail.notFound')} action={<Button onClick={() => navigate('/tasks')}>{t('common.back')}</Button>} />;

  const artifacts = artifactsQuery.data?.artifacts ?? [];
  const reviewState =
    task.review_state ?? (task.state === 'SUCCEEDED' && task.result_uri ? 'pending' : null);
  const reviewMeta = reviewStateMeta(reviewState);
  const manifestMissing =
    artifactsQuery.isError ||
    (task.state === 'SUCCEEDED' && artifactsQuery.data?.manifest === null && artifacts.length === 0);

  return (
    <div>
      <PageHeader
        title={t('task.detail.title')}
        actions={
          <Space wrap size={8}>
            <Button icon={<ArrowLeftOutlined />} onClick={() => navigate('/tasks')}>
              {t('common.back')}
            </Button>
            <Button icon={<ReloadOutlined />} onClick={() => void taskQuery.refetch()}>
              {t('common.refresh')}
            </Button>
          </Space>
        }
      />

      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <TaskSummaryCard
          task={task}
          onCancel={() => void handleCancel()}
          cancelling={cancelMutation.isPending}
        />

        {reviewState ? (
          <Card title={t('task.detail.review')} size="small" data-testid="task-review-state">
            <Space wrap size={12}>
              <PresetMetaTag color={reviewMeta.color}>{reviewMeta.label}</PresetMetaTag>
              {task.reviewer_uid ? (
                <Typography.Text type="secondary">
                  {t('task.detail.reviewer')}：{task.reviewer_uid}
                </Typography.Text>
              ) : null}
              {task.adopted_at ? (
                <Typography.Text type="secondary">
                  {t('task.detail.adoptedAt')}：{task.adopted_at}
                </Typography.Text>
              ) : null}
              <Button type="link" onClick={() => navigate('/review')}>
                {t('task.detail.openReview')}
              </Button>
            </Space>
          </Card>
        ) : null}

        <TaskApprovals taskId={id} enabled={Boolean(task)} />

        <Row gutter={[16, 16]}>
          <Col xs={24} lg={10}>
            <Space direction="vertical" size={16} style={{ width: '100%' }}>
              <Card title={t('task.detail.timeline')} size="small">
                <TaskStateTimeline
                  events={eventsQuery.data ?? []}
                  currentState={task.state}
                  attempts={task.attempts}
                  maxAttempts={task.max_attempts}
                  loading={eventsQuery.isLoading}
                />
              </Card>
              <TaskQueuePosition
                taskId={id}
                enabled={task.state === 'QUEUED' || task.state === 'ADMITTED'}
              />
            </Space>
          </Col>
          <Col xs={24} lg={14}>
            <Card title={t('task.detail.logs')} size="small">
              <TaskLogViewer taskId={id} active={active} />
            </Card>
          </Col>
        </Row>

        <Card title={t('task.detail.artifacts')} size="small">
          {manifestMissing ? (
            <Alert
              type="warning"
              showIcon
              message={t('artifacts.manifestMissing')}
              action={
                <Button size="small" onClick={() => void artifactsQuery.refetch()}>
                  {t('common.retry')}
                </Button>
              }
            />
          ) : (
            <TaskArtifactList
              taskId={id}
              artifacts={artifacts}
              loading={artifactsQuery.isLoading}
              onDownload={(artifact) => void handleDownload(artifact)}
            />
          )}
          {task.result_uri && artifacts.length === 0 ? (
            <Typography.Paragraph style={{ marginTop: 8, marginBottom: 0 }}>
              {t('artifacts.fallback')}：<Typography.Text copyable>{task.result_uri}</Typography.Text>
            </Typography.Paragraph>
          ) : null}
        </Card>

        <DistributionPanel taskId={id} />
      </Space>
    </div>
  );
}