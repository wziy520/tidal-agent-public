import { Tag, Timeline, Typography } from 'antd';
import { STATE_META, type TaskEvent, type TaskState } from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime, formatRelative } from '../../utils/datetime';
import { EmptyState } from '../common/EmptyState';

export interface TaskStateTimelineProps {
  events: TaskEvent[];
  currentState: TaskState;
  attempts: number;
  maxAttempts: number;
  loading?: boolean;
}

const DOT_COLORS: Record<string, string> = {
  DRAFT: 'gray',
  QUEUED: 'gold',
  ADMITTED: 'blue',
  RUNNING: 'blue',
  CHECKPOINTED: 'cyan',
  PREEMPTED: 'red',
  SUCCEEDED: 'green',
  FAILED: 'red',
  CANCELLED: 'gray',
  EXPIRED: 'orange',
};

function actorLabel(actor: string): string {
  return actor.startsWith('system') ? t('timeline.system') : actor;
}

function loopMarker(event: TaskEvent): string | null {
  if (event.from_state === 'PREEMPTED' && event.to_state === 'QUEUED') return t('timeline.requeue');
  if (event.from_state === 'CHECKPOINTED' && event.to_state === 'PREEMPTED') return t('timeline.preempted');
  if (event.to_state === 'RUNNING' && event.from_state === 'ADMITTED' && event.reason.includes('恢复')) {
    return t('timeline.resume');
  }
  return null;
}

/** RUNNING→CHECKPOINTED→PREEMPTED→QUEUED 呈现为同一任务的循环回路，并标注尝试次数（TC-06）。 */
export function TaskStateTimeline({
  events,
  currentState,
  attempts,
  maxAttempts,
  loading = false,
}: TaskStateTimelineProps) {
  if (loading) {
    return <Typography.Text type="secondary">{t('timeline.loading')}</Typography.Text>;
  }
  if (events.length === 0) {
    return <EmptyState title={t('timeline.empty')} />;
  }

  const sorted = [...events].sort((a, b) => a.ts.localeCompare(b.ts));
  let runningCount = 0;
  const items = sorted.map((event, index) => {
    if (event.to_state === 'RUNNING') runningCount += 1;
    const isCurrent = index === sorted.length - 1 && event.to_state === currentState;
    const marker = loopMarker(event);
    const attemptNumber =
      event.to_state === 'RUNNING' && runningCount > 1 && attempts >= runningCount ? runningCount : null;
    return {
      color: DOT_COLORS[event.to_state] ?? 'gray',
      dot: isCurrent ? <span aria-hidden style={{ fontSize: 14 }}>●</span> : undefined,
      children: (
        <div style={{ opacity: isCurrent ? 1 : 0.9 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <strong style={{ fontSize: isCurrent ? 15 : 14 }}>
              {STATE_META[event.to_state].label}
            </strong>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {STATE_META[event.from_state].label} →
            </Typography.Text>
            {isCurrent ? <Tag color="processing">{t('timeline.current')}</Tag> : null}
            {attemptNumber ? (
              <Tag color="purple">{t('timeline.attempt', { n: attemptNumber })}</Tag>
            ) : null}
            {marker ? <Tag color="volcano">{marker}</Tag> : null}
          </div>
          {event.reason ? (
            <Typography.Text type="secondary" style={{ display: 'block', fontSize: 12 }}>
              {event.reason}
            </Typography.Text>
          ) : null}
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {actorLabel(event.actor)} · {formatRelative(event.ts)} · {formatDateTime(event.ts)}
          </Typography.Text>
        </div>
      ),
    };
  });

  return (
    <>
      <Timeline items={items} />
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {attempts}/{maxAttempts}
      </Typography.Text>
    </>
  );
}