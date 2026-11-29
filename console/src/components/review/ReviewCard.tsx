import { Button, Card, Checkbox, Tag, Typography } from 'antd';
import { TASK_TYPE_META } from '../../api/types';
import type { ReviewItem } from '../../api/reviewTypes';
import {
  DANGER_TEXT_COLOR,
  SECONDARY_TEXT_COLOR,
  reviewStateMeta,
} from '../../api/reviewTypes';
import { t } from '../../i18n';
import { RelativeTime } from '../common/RelativeTime';
import { CopyButton } from '../common/CopyButton';
import { DiffPreview } from './DiffPreview';
import { DistributionReceipt } from './DistributionReceipt';
import { RiskBadge } from './RiskBadge';

export interface ReviewCardProps {
  item: ReviewItem;
  selected: boolean;
  busy?: boolean;
  onSelectChange: (taskId: string, selected: boolean) => void;
  onAdopt: (item: ReviewItem) => void;
  onReject: (item: ReviewItem) => void;
  onAdoptWithEdits: (item: ReviewItem) => void;
  onDetail: (item: ReviewItem) => void;
}

export function ReviewCard({
  item,
  selected,
  busy = false,
  onSelectChange,
  onAdopt,
  onReject,
  onAdoptWithEdits,
  onDetail,
}: ReviewCardProps) {
  const pending = item.review_state === 'pending';
  const stateMeta = reviewStateMeta(item.review_state);

  return (
    <Card
      size="small"
      data-testid={`review-card-${item.task_id}`}
      className={`review-card${selected ? ' review-card--selected' : ''}`}
      aria-busy={busy}
      title={
        <span className="review-card__title">
          {pending ? (
            <Checkbox
              checked={selected}
              disabled={busy}
              aria-label={t('review.select', { title: item.title })}
              onChange={(event) => onSelectChange(item.task_id, event.target.checked)}
            />
          ) : null}
          <span className="review-card__title-text" title={item.title}>
            {item.title}
          </span>
        </span>
      }
      extra={
        <span className="review-card__badges">
          {!pending ? (
            <Tag
              style={{
                marginInlineEnd: 0,
                color: item.review_state === 'rejected' ? DANGER_TEXT_COLOR : '#237804',
                background: item.review_state === 'rejected' ? '#fff1f0' : '#f6ffed',
                borderColor: item.review_state === 'rejected' ? '#ffccc7' : '#bbf7d0',
              }}
            >
              {stateMeta.label}
            </Tag>
          ) : null}
          <RiskBadge level={item.risk_level} />
        </span>
      }
    >
      <div className="review-card__meta">
        <Tag color="geekblue" style={{ marginInlineEnd: 0 }}>
          {TASK_TYPE_META[item.task_type].label}
        </Tag>
        <Typography.Text style={{ fontSize: 12, color: SECONDARY_TEXT_COLOR }}>
          <RelativeTime value={item.created_at} />
        </Typography.Text>
        {item.adopted_at ? (
          <Typography.Text style={{ fontSize: 12, color: SECONDARY_TEXT_COLOR }}>
            {t('review.adoptedAt')} <RelativeTime value={item.adopted_at} />
          </Typography.Text>
        ) : null}
        {item.rejected_at ? (
          <Typography.Text style={{ fontSize: 12, color: SECONDARY_TEXT_COLOR }}>
            {t('review.rejectedAt')} <RelativeTime value={item.rejected_at} />
          </Typography.Text>
        ) : null}
      </div>

      <section className="review-card__section">
        <p className="review-card__label">{t('review.aiSelfReview')}</p>
        <div className="review-card__ai">{item.ai_self_review}</div>
      </section>

      {item.document_preview ? (
        <section className="review-card__section">
          <p className="review-card__label">{t('review.preview')}</p>
          <DiffPreview
            content={item.document_preview}
            plain
            ariaLabel={`${t('review.preview')} ${item.title}`}
          />
        </section>
      ) : null}

      <section className="review-card__section">
        <p className="review-card__label">{t('review.diffSummary')}</p>
        <DiffPreview
          content={item.diff_summary}
          ariaLabel={`${t('review.diffSummary')} ${item.title}`}
        />
      </section>

      {item.artifact_uri ? (
        <div className="review-card__artifact">
          <span className="review-card__label" style={{ margin: 0 }}>
            {t('review.artifact')}
          </span>
          <Typography.Text code>{item.artifact_uri}</Typography.Text>
          <CopyButton text={item.artifact_uri} />
        </div>
      ) : null}

      {item.rejection_feedback ? (
        <Typography.Text className="review-card__feedback">
          {t('review.rejectionFeedback', { feedback: item.rejection_feedback })}
        </Typography.Text>
      ) : null}

      <DistributionReceipt item={item} />

      <div className="review-card__actions">
        <Button size="small" onClick={() => onDetail(item)}>
          {t('review.detail.open')}
        </Button>
        {pending ? (
          <>
            <Button
              type="primary"
              size="small"
              disabled={busy}
              loading={busy}
              title={t('review.adoptTitle', { title: item.title })}
              onClick={() => onAdopt(item)}
            >
              {t('review.adopt')}
            </Button>
            <Button
              size="small"
              danger
              disabled={busy}
              style={{ color: DANGER_TEXT_COLOR, borderColor: DANGER_TEXT_COLOR }}
              title={t('review.rejectTitle', { title: item.title })}
              onClick={() => onReject(item)}
            >
              {t('review.reject')}
            </Button>
            <Button
              size="small"
              disabled={busy}
              title={t('review.editTitle', { title: item.title })}
              onClick={() => onAdoptWithEdits(item)}
            >
              {t('review.adoptWithEdits')}
            </Button>
          </>
        ) : null}
      </div>
    </Card>
  );
}