import { t } from '../../i18n';

export interface ReviewQueueSummaryProps {
  /** 服务端 meta.total：当前状态过滤下的总量。 */
  total: number;
  /** 当前页渲染数量。 */
  visible: number;
  /** 当前页高风险数量（不参与风险徽标排序断言）。 */
  high: number;
  selected: number;
  pending: boolean;
}

/**
 * 审核队列概览：回答「今天要审多少、风险多高、还要多久」。
 * 数字标签刻意避开「高风险」三字独立节点，风险徽标仍是唯一风险语义来源。
 */
export function ReviewQueueSummary({
  total,
  visible,
  high,
  selected,
  pending,
}: ReviewQueueSummaryProps) {
  const minutes = Math.max(1, Math.round(visible * 2));
  return (
    <section className="review-summary" data-testid="review-summary" aria-label={t('review.summary.aria')}>
      <div className="review-stat">
        <p className="review-stat__label">{pending ? t('review.summary.pending') : t('review.summary.history')}</p>
        <p className="review-stat__value">{total}</p>
        <p className="review-stat__hint">{pending ? t('review.summary.pendingHint') : t('review.summary.historyHint')}</p>
      </div>
      <div className="review-stat review-stat--risk">
        <p className="review-stat__label">{t('review.summary.high')}</p>
        <p className="review-stat__value">{high}</p>
        <p className="review-stat__hint">{t('review.summary.highHint')}</p>
      </div>
      <div className="review-stat">
        <p className="review-stat__label">{t('review.summary.visible')}</p>
        <p className="review-stat__value">{visible}</p>
        <p className="review-stat__hint">{t('review.summary.estimate', { n: minutes })}</p>
      </div>
      <div className="review-stat review-stat--selected">
        <p className="review-stat__label">{t('review.summary.selectedLabel')}</p>
        <p className="review-stat__value" data-testid="review-selected-count">
          {selected}
        </p>
        <p className="review-stat__hint">
          {selected > 0 ? t('review.summary.selected', { n: selected }) : t('review.summary.noSelection')}
        </p>
      </div>
    </section>
  );
}