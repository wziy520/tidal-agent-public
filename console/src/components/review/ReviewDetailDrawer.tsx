import { Alert, Button, Descriptions, Drawer, List, Skeleton, Space, Tag, Typography } from 'antd';
import { STATE_META, TASK_TYPE_META, type Task, type TaskState } from '../../api/types';
import type { ReviewDetail } from '../../api/reviewTypes';
import { RISK_META, SECONDARY_TEXT_COLOR } from '../../api/reviewTypes';
import { useReviewDetail } from '../../hooks/useReview';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';
import { TaskStateTimeline } from '../tasks/TaskStateTimeline';
import { DiffPreview } from './DiffPreview';
import { DistributionReceipt } from './DistributionReceipt';

export interface ReviewDetailDrawerProps {
  taskId: string | null;
  onClose: () => void;
}

function TaskFacts({ detail }: { detail: ReviewDetail }) {
  const task = detail.task as unknown as Task;
  const state = (task.state ?? 'SUCCEEDED') as TaskState;
  return (
    <Descriptions
      size="small"
      column={1}
      styles={{ label: { width: 104, color: SECONDARY_TEXT_COLOR } }}
    >
      <Descriptions.Item label={t('review.detail.taskId')}>
        <Typography.Text code>{detail.task_id}</Typography.Text>
      </Descriptions.Item>
      <Descriptions.Item label={t('review.detail.type')}>
        {TASK_TYPE_META[detail.task_type].label}
      </Descriptions.Item>
      <Descriptions.Item label={t('review.detail.state')}>
        <Tag color={STATE_META[state]?.color ?? 'default'}>
          {STATE_META[state]?.label ?? state}
        </Tag>
      </Descriptions.Item>
      <Descriptions.Item label={t('review.detail.risk')}>
        <Tag style={{ color: RISK_META[detail.risk_level].fg, background: RISK_META[detail.risk_level].bg }}>
          {RISK_META[detail.risk_level].label}
        </Tag>
      </Descriptions.Item>
      <Descriptions.Item label={t('review.detail.owner')}>{detail.owner_uid}</Descriptions.Item>
      <Descriptions.Item label={t('review.detail.finishedAt')}>
        {task.finished_at ? formatDateTime(task.finished_at) : '—'}
      </Descriptions.Item>
      <Descriptions.Item label={t('review.detail.resultUri')}>
        <Typography.Text code style={{ wordBreak: 'break-all' }}>
          {detail.artifact_uri ?? '—'}
        </Typography.Text>
      </Descriptions.Item>
    </Descriptions>
  );
}

function DetailBody({ detail }: { detail: ReviewDetail }) {
  const task = detail.task as unknown as Task;
  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <section>
        <Typography.Title level={5} style={{ marginTop: 0 }}>
          {t('review.detail.facts')}
        </Typography.Title>
        <TaskFacts detail={detail} />
      </section>

      {detail.risk_flags.length > 0 ? (
        <section>
          <Typography.Title level={5}>{t('review.detail.riskFlags')}</Typography.Title>
          <Space direction="vertical" size={4} style={{ width: '100%' }}>
            {detail.risk_flags.map((flag) => (
              <div key={flag.code} style={{ display: 'flex', gap: 8, alignItems: 'flex-start' }}>
                <Tag
                  style={{
                    marginInlineEnd: 0,
                    color: RISK_META[flag.level].fg,
                    background: RISK_META[flag.level].bg,
                  }}
                >
                  {RISK_META[flag.level].label}
                </Tag>
                <Typography.Text style={{ fontSize: 13 }}>{flag.message}</Typography.Text>
              </div>
            ))}
          </Space>
        </section>
      ) : null}

      <section>
        <Typography.Title level={5}>{t('review.aiSelfReview')}</Typography.Title>
        <Typography.Paragraph style={{ marginBottom: 0 }}>
          {detail.ai_self_review}
        </Typography.Paragraph>
      </section>

      <section>
        <Typography.Title level={5}>{t('review.diffSummary')}</Typography.Title>
        <DiffPreview
          content={detail.diff_summary}
          maxHeight={420}
          ariaLabel={`${t('review.diffSummary')} ${detail.title}`}
        />
      </section>

      {detail.document_preview ? (
        <section>
          <Typography.Title level={5}>{t('review.preview')}</Typography.Title>
          <DiffPreview content={detail.document_preview} plain maxHeight={420} />
        </section>
      ) : null}

      {detail.edited_artifact ? (
        <section>
          <Typography.Title level={5}>{t('review.detail.editedArtifact')}</Typography.Title>
          <DiffPreview content={detail.edited_artifact} maxHeight={420} />
        </section>
      ) : null}

      <section>
        <Typography.Title level={5}>{t('review.detail.artifacts')}</Typography.Title>
        {detail.artifacts.length === 0 ? (
          <Typography.Text style={{ color: SECONDARY_TEXT_COLOR }}>
            {t('review.detail.noArtifacts')}
          </Typography.Text>
        ) : (
          <List
            size="small"
            dataSource={detail.artifacts}
            rowKey={(artifact) => String(artifact.path ?? artifact.name ?? 'artifact')}
            renderItem={(artifact) => (
              <List.Item>
                <Typography.Text code style={{ fontFamily: 'ui-monospace, Menlo, Consolas, monospace' }}>
                  {artifact.path ?? artifact.name ?? '—'}
                </Typography.Text>
                <Typography.Text style={{ fontSize: 12, color: SECONDARY_TEXT_COLOR }}>
                  {typeof artifact.size === 'number' ? `${artifact.size} B` : ''}
                </Typography.Text>
              </List.Item>
            )}
          />
        )}
      </section>

      <section>
        <Typography.Title level={5}>{t('review.detail.steps')}</Typography.Title>
        <TaskStateTimeline
          events={detail.steps}
          currentState={(task.state ?? 'SUCCEEDED') as TaskState}
          attempts={task.attempts ?? 0}
          maxAttempts={task.max_attempts ?? 1}
        />
      </section>

      <section>
        <DistributionReceipt item={detail} />
      </section>
    </Space>
  );
}

/** 审核详情抽屉：接 GET /review/{task_id}，展示步骤/产物/风险/回执（P1-1）。 */
export function ReviewDetailDrawer({ taskId, onClose }: ReviewDetailDrawerProps) {
  const detailQuery = useReviewDetail(taskId);
  return (
    <Drawer
      open={taskId !== null}
      onClose={onClose}
      width={720}
      title={t('review.detail.title')}
      destroyOnHidden
      data-testid="review-detail-drawer"
    >
      {detailQuery.isLoading ? <Skeleton active paragraph={{ rows: 10 }} /> : null}
      {detailQuery.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('review.detail.loadError')}
          action={
            <Button size="small" onClick={() => void detailQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}
      {detailQuery.data ? <DetailBody detail={detailQuery.data} /> : null}
    </Drawer>
  );
}