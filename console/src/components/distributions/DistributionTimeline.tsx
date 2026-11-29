import { Button, Space, Tag, Timeline, Typography } from 'antd';
import {
  DISTRIBUTION_KIND_META,
  DISTRIBUTION_STATE_META,
  type DistributionRecord,
  type DistributionTarget,
} from '../../api/types';
import { t } from '../../i18n';
import { RelativeTime } from '../common/RelativeTime';

export interface DistributionTimelineProps {
  records: DistributionRecord[];
  retryingId?: string | null;
  onRetry?: (record: DistributionRecord) => void;
}

export function describeDistributionTarget(target: DistributionTarget): string {
  if (target.kind === 'git_push') {
    return [target.host, target.repo, target.branch].filter(Boolean).join(' / ') || t('common.none');
  }
  if (target.kind === 'file_sync') return target.path_prefix ?? t('common.none');
  if (target.kind === 'webhook') return target.webhook_url ?? target.host ?? t('common.none');
  return DISTRIBUTION_KIND_META.console.label;
}

/** result_ref：完整 URL 原样链接；git_push 的 commit SHA 拼仓库提交地址；其余 URI 作为可复制文本。 */
export function resolveResultHref(record: DistributionRecord): string | null {
  const ref = record.result_ref;
  if (!ref) return null;
  if (/^https?:\/\//i.test(ref)) return ref;
  if (record.target.kind === 'git_push' && record.target.host && record.target.repo) {
    return `https://${record.target.host}/${record.target.repo}/commit/${encodeURIComponent(ref)}`;
  }
  if (record.target.kind === 'file_sync' && /^[a-z][a-z0-9+.-]*:\/\//i.test(ref)) return ref;
  return null;
}

function ResultRef({ record }: { record: DistributionRecord }) {
  if (!record.result_ref) return null;
  const href = resolveResultHref(record);
  return (
    <Typography.Paragraph style={{ marginBottom: 4 }}>
      <Typography.Text type="secondary">{t('distribution.result')}：</Typography.Text>
      {href ? (
        <Typography.Link href={href} target="_blank" rel="noopener noreferrer">
          {record.result_ref}
        </Typography.Link>
      ) : (
        <Typography.Text code copyable>
          {record.result_ref}
        </Typography.Text>
      )}
    </Typography.Paragraph>
  );
}

function RecordBody({
  record,
  retryingId,
  onRetry,
}: {
  record: DistributionRecord;
  retryingId?: string | null;
  onRetry?: (record: DistributionRecord) => void;
}) {
  const meta = DISTRIBUTION_STATE_META[record.state];
  const canRetry = record.state === 'failed' && record.attempts < 3 && Boolean(onRetry);

  return (
    <div>
      <Space wrap size={8} style={{ marginBottom: 4 }}>
        <Tag color={meta.color}>{meta.label}</Tag>
        <Typography.Text strong>{DISTRIBUTION_KIND_META[record.target.kind].label}</Typography.Text>
        <Typography.Text type="secondary">{describeDistributionTarget(record.target)}</Typography.Text>
        <Typography.Text type="secondary">
          {t('distribution.attempts', { n: record.attempts })}
        </Typography.Text>
        <RelativeTime value={record.updated_at} />
      </Space>
      <ResultRef record={record} />
      {record.error ? (
        <Typography.Paragraph type="danger" style={{ marginBottom: 4 }}>
          {t('distribution.error')}：{record.error}
        </Typography.Paragraph>
      ) : null}
      {record.state === 'conflict_mr' ? (
        <Typography.Paragraph type="warning" style={{ marginBottom: 4 }}>
          {t('distribution.conflictHint')}
        </Typography.Paragraph>
      ) : null}
      {canRetry ? (
        <Button
          size="small"
          loading={retryingId === record.id}
          onClick={() => onRetry?.(record)}
        >
          {retryingId === record.id ? t('distribution.retrying') : t('distribution.retry')}
        </Button>
      ) : null}
    </div>
  );
}

export function DistributionTimeline({
  records,
  retryingId,
  onRetry,
}: DistributionTimelineProps) {
  const ordered = [...records].sort((a, b) => a.created_at.localeCompare(b.created_at));
  return (
    <Timeline
      items={ordered.map((record) => ({
        color: DISTRIBUTION_STATE_META[record.state].timelineColor,
        children: <RecordBody record={record} retryingId={retryingId} onRetry={onRetry} />,
      }))}
    />
  );
}