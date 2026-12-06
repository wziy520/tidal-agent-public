import { Space, Tag, Typography } from 'antd';
import type {
  ReviewDistributionReceipt,
  ReviewDistributionTarget,
  ReviewItem,
} from '../../api/reviewTypes';
import { SECONDARY_TEXT_COLOR } from '../../api/reviewTypes';
import { localizedMeta, t } from '../../i18n';

const MONO = 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace';

const STATE_META: Record<string, { label: string; fg: string; bg: string }> = localizedMeta({
  delivered: { label: 'distributionState.delivered.label', fg: '#237804', bg: '#f6ffed' },
  conflict_mr: { label: 'distributionState.conflict_mr.label', fg: '#0550ae', bg: '#f0f7ff' },
  failed: { label: 'distributionState.failed.label', fg: '#a8071a', bg: '#fff1f0' },
  pending: { label: 'distributionState.pending.label', fg: '#595959', bg: '#fafafa' },
  distributing: { label: 'distributionState.distributing.label', fg: '#ad4e00', bg: '#fff7e6' },
});

export function targetLabel(target: ReviewDistributionTarget | null | undefined): string {
  if (!target) return t('review.distribution.unknown');
  switch (target.kind) {
    case 'git_push':
      return t('review.distribution.mr', {
        repo: `${target.host ?? ''}/${target.repo ?? ''}`.replace(/^\/+/, ''),
        branch: target.branch ?? 'main',
      });
    case 'file_sync':
      return t('review.distribution.fileSync', {
        prefix: target.path_prefix ?? '—',
      });
    case 'console':
      return t('review.distribution.console');
    case 'webhook':
      return t('review.distribution.webhook', {
        host: target.webhook_url ?? '—',
      });
    default:
      return String(target.kind);
  }
}

export interface DistributionReceiptProps {
  item: ReviewItem;
  /** Show the plan even when the item is already decided. */
  showPlan?: boolean;
}

function ReceiptRow({ receipt }: { receipt: ReviewDistributionReceipt }) {
  const meta = STATE_META[receipt.state] ?? STATE_META.pending;
  return (
    <div
      data-testid="distribution-receipt-row"
      style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}
    >
      <Tag style={{ color: meta.fg, background: meta.bg, borderColor: meta.fg, marginInlineEnd: 0 }}>
        {meta.label}
      </Tag>
      <Typography.Text style={{ fontSize: 12, color: SECONDARY_TEXT_COLOR }}>
        {receipt.kind ? targetLabel(receipt.target) : t('review.distribution.failedHint')}
      </Typography.Text>
      {receipt.mr_url ? (
        <a href={receipt.mr_url} target="_blank" rel="noreferrer">
          {t('review.distribution.openMr')}
        </a>
      ) : null}
      {receipt.commit ? (
        <Typography.Text code style={{ fontSize: 12, fontFamily: MONO }}>
          {t('review.distribution.commit', { sha: receipt.commit.slice(0, 12) })}
        </Typography.Text>
      ) : null}
      {receipt.uri ? (
        <Typography.Text style={{ fontSize: 12, fontFamily: MONO, wordBreak: 'break-all' }}>
          {receipt.uri}
        </Typography.Text>
      ) : null}
      {receipt.error ? (
        <Typography.Text style={{ fontSize: 12, color: '#a8071a' }}>
          {receipt.error}
        </Typography.Text>
      ) : null}
    </div>
  );
}

/** 采纳前后的分发目标与回执（MR URL / commit / 文件 URI）。 */
export function DistributionReceipt({ item, showPlan = true }: DistributionReceiptProps) {
  const plan = item.distribution ?? [];
  const receipts = item.distribution_receipt ?? [];
  const pending = item.review_state === 'pending';
  if (plan.length === 0 && receipts.length === 0) return null;

  return (
    <Space direction="vertical" size={4} style={{ width: '100%' }} data-testid="distribution-receipt">
      {showPlan && plan.length > 0 ? (
        <Space size={6} wrap>
          <Typography.Text strong style={{ fontSize: 12 }}>
            {t('review.distribution.plan')}
          </Typography.Text>
          {plan.map((target, index) => (
            <Tag key={`${target.kind}-${index}`} color="blue">
              {targetLabel(target)}
            </Tag>
          ))}
        </Space>
      ) : null}
      {!pending && receipts.length > 0 ? (
        <Space direction="vertical" size={4} style={{ width: '100%' }}>
          <Typography.Text strong style={{ fontSize: 12 }}>
            {t('review.distribution.receipt')}
          </Typography.Text>
          {receipts.map((receipt, index) => (
            <ReceiptRow key={receipt.distribution_id ?? `receipt-${index}`} receipt={receipt} />
          ))}
        </Space>
      ) : null}
    </Space>
  );
}