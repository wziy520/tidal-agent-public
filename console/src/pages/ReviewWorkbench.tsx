import { useMemo, useState } from 'react';
import { Alert, Button, Modal, Typography } from 'antd';
import { useNavigate } from 'react-router-dom';
import type {
  ReviewItem,
  ReviewListQuery,
  ReviewSort,
  ReviewStateFilter,
  RiskLevel,
} from '../api/reviewTypes';
import { RISK_META, SECONDARY_TEXT_COLOR, sortReviewItems } from '../api/reviewTypes';
import { useAdoptReview, useReviewQueue } from '../hooks/useReview';
import { EditAdoptModal } from '../components/review/EditAdoptModal';
import { FeedbackModal, type FeedbackTarget } from '../components/review/FeedbackModal';
import { RejectDialog } from '../components/review/RejectDialog';
import { ReviewCard } from '../components/review/ReviewCard';
import { ReviewDetailDrawer } from '../components/review/ReviewDetailDrawer';
import { ReviewQueueSummary } from '../components/review/ReviewQueueSummary';
import { ReviewToolbar } from '../components/review/ReviewToolbar';
import { EmptyState } from '../components/common/EmptyState';
import { PageHeader } from '../components/common/PageHeader';
import { PageSkeleton } from '../components/common/PageSkeleton';
import { MetaTag } from '../components/common/MetaTag';
import { t } from '../i18n';
import { notify } from '../utils/notify';

const QUEUE_LIMIT = 50;

/** 自主审核工作台（Spec 15 §1）：登录默认首页，产物级卡片流。 */
export default function ReviewWorkbench() {
  const navigate = useNavigate();
  const [stateFilter, setStateFilter] = useState<ReviewStateFilter>('pending');
  const [risk, setRisk] = useState<RiskLevel | undefined>(undefined);
  const [sort, setSort] = useState<ReviewSort>('risk');
  const [search, setSearch] = useState('');
  const [selected, setSelected] = useState<string[]>([]);
  const [pendingIds, setPendingIds] = useState<string[]>([]);
  const [rejectItem, setRejectItem] = useState<ReviewItem | null>(null);
  const [editItem, setEditItem] = useState<ReviewItem | null>(null);
  const [detailTaskId, setDetailTaskId] = useState<string | null>(null);
  const [batchOpen, setBatchOpen] = useState(false);
  const [feedbackTargets, setFeedbackTargets] = useState<FeedbackTarget[]>([]);

  const query = useMemo<ReviewListQuery>(
    () => ({ state: stateFilter, risk, page: 1, limit: QUEUE_LIMIT }),
    [stateFilter, risk],
  );
  const queueQuery = useReviewQueue(query, sort);
  const adoptMutation = useAdoptReview();

  const items = useMemo(
    () => sortReviewItems(queueQuery.data?.items ?? [], sort),
    [queueQuery.data, sort],
  );
  const visibleItems = useMemo(() => {
    const keyword = search.trim().toLowerCase();
    if (!keyword) return items;
    return items.filter(
      (item) =>
        item.title.toLowerCase().includes(keyword) ||
        item.diff_summary.toLowerCase().includes(keyword) ||
        item.ai_self_review.toLowerCase().includes(keyword),
    );
  }, [items, search]);
  const pendingMode = stateFilter === 'pending';

  const highCount = visibleItems.filter((item) => item.risk_level === 'high').length;
  const selectableIds = visibleItems.map((item) => item.task_id);
  const allSelected =
    selectableIds.length > 0 && selectableIds.every((id) => selected.includes(id));
  const selectedItems = items.filter((item) => selected.includes(item.task_id));
  const total = queueQuery.data?.meta.total ?? items.length;

  const markPending = (ids: string[]): void => {
    setPendingIds((previous) => [...new Set([...previous, ...ids])]);
  };
  const clearPending = (ids: string[]): void => {
    setPendingIds((previous) => previous.filter((id) => !ids.includes(id)));
  };

  /** 单次合并反馈：批量采纳不逐条弹窗，所有目标共享一个表单。 */
  const pushFeedback = (targets: FeedbackTarget[]): void => {
    if (targets.length > 0) setFeedbackTargets(targets);
  };

  const handleStateChange = (next: ReviewStateFilter): void => {
    setStateFilter(next);
    setSelected([]);
  };

  const handleRiskChange = (next?: RiskLevel): void => {
    setRisk(next);
    // 被筛掉的 id 不能继续计入批量作用范围（P2-3）。
    setSelected([]);
  };

  const handleSelectChange = (taskId: string, checked: boolean): void => {
    setSelected((previous) =>
      checked
        ? [...previous.filter((id) => id !== taskId), taskId]
        : previous.filter((id) => id !== taskId),
    );
  };

  const handleToggleAll = (checked: boolean): void => {
    setSelected((previous) =>
      checked
        ? [...new Set([...previous, ...selectableIds])]
        : previous.filter((id) => !selectableIds.includes(id)),
    );
  };

  const handleAdopt = async (item: ReviewItem): Promise<void> => {
    markPending([item.task_id]);
    try {
      await adoptMutation.mutateAsync(item.task_id);
      setSelected((previous) => previous.filter((id) => id !== item.task_id));
      pushFeedback([{ taskId: item.task_id, title: item.title }]);
      notify.success(t('review.adoptDone'));
    } catch {
      // API 层已统一 toast。
    } finally {
      clearPending([item.task_id]);
    }
  };

  const handleBatchAdopt = async (): Promise<void> => {
    const targets = items.filter((item) => selected.includes(item.task_id));
    if (targets.length === 0) {
      setBatchOpen(false);
      return;
    }
    markPending(targets.map((item) => item.task_id));
    const results = await Promise.allSettled(
      targets.map((item) => adoptMutation.mutateAsync(item.task_id)),
    );
    const adopted = targets.filter(
      (_item, index) => results[index].status === 'fulfilled',
    );
    clearPending(targets.map((item) => item.task_id));
    setSelected([]);
    setBatchOpen(false);
    if (adopted.length > 0) {
      pushFeedback(adopted.map((item) => ({ taskId: item.task_id, title: item.title })));
    }
    if (adopted.length === targets.length) {
      notify.success(t('review.batchDone', { n: targets.length }));
    } else {
      notify.warning(
        t('review.batchPartial', { done: adopted.length, failed: targets.length - adopted.length }),
      );
    }
  };

  return (
    <div className="review-workbench" data-testid="review-workbench">
      <PageHeader title={t('review.title')} subtitle={t('review.subtitle')} />

      <ReviewQueueSummary
        total={total}
        visible={visibleItems.length}
        high={highCount}
        selected={selected.length}
        pending={pendingMode}
      />

      <ReviewToolbar
        state={stateFilter}
        risk={risk}
        sort={sort}
        selectedCount={selected.length}
        search={search}
        allSelected={allSelected}
        loading={queueQuery.isFetching}
        onStateChange={handleStateChange}
        onRiskChange={handleRiskChange}
        onSortChange={setSort}
        onSearchChange={setSearch}
        onToggleAll={handleToggleAll}
        onBatchAdopt={() => setBatchOpen(true)}
        onRefresh={() => void queueQuery.refetch()}
      />

      {queueQuery.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('review.loadError')}
          action={
            <Button size="small" onClick={() => void queueQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}

      {queueQuery.isLoading ? (
        <PageSkeleton />
      ) : visibleItems.length === 0 ? (
        <EmptyState
          title={pendingMode ? t('review.empty') : t('review.emptyHistory')}
          description={
            pendingMode ? t('review.emptyDescription') : t('review.emptyHistoryDescription')
          }
          action={
            pendingMode ? (
              <div className="review-empty-actions">
                <Button type="primary" onClick={() => navigate('/tasks/new')}>
                  {t('review.emptyCreate')}
                </Button>
                <Button onClick={() => navigate('/dashboard')}>{t('review.emptyDashboard')}</Button>
              </div>
            ) : undefined
          }
        />
      ) : (
        <div className="review-grid" role="list" aria-label={t('review.listAria')}>
          {visibleItems.map((item) => (
            <div role="listitem" key={item.task_id}>
              <ReviewCard
                item={item}
                selected={selected.includes(item.task_id)}
                busy={pendingIds.includes(item.task_id)}
                onSelectChange={handleSelectChange}
                onAdopt={(target) => void handleAdopt(target)}
                onReject={setRejectItem}
                onAdoptWithEdits={setEditItem}
                onDetail={(target) => setDetailTaskId(target.task_id)}
              />
            </div>
          ))}
        </div>
      )}

      <Modal
        open={batchOpen}
        title={t('review.batchTitle', { n: selectedItems.length })}
        okText={t('review.batchConfirm')}
        cancelText={t('common.cancel')}
        confirmLoading={pendingIds.length > 0}
        onOk={() => void handleBatchAdopt()}
        onCancel={() => setBatchOpen(false)}
        width={560}
        destroyOnHidden
      >
        <div className="review-batch">
          <Typography.Paragraph style={{ margin: 0, color: SECONDARY_TEXT_COLOR }}>
            {t('review.batchDescription')}
          </Typography.Paragraph>
          <div className="review-batch__summary">
            {(['high', 'medium', 'low'] as const).map((level) => {
              const count = selectedItems.filter((item) => item.risk_level === level).length;
              return count > 0 ? (
                <MetaTag key={level} tone={level === 'high' ? 'error' : level === 'medium' ? 'warning' : 'success'}>
                  {`${RISK_META[level].label} ${count}`}
                </MetaTag>
              ) : null;
            })}
            <span>{t('review.batchTargets', { n: selectedItems.length })}</span>
          </div>
          <ul className="review-batch__list">
            {selectedItems.map((item) => (
              <li key={item.task_id} className="review-batch__item">
                <span>{item.title}</span>
                <span
                  style={{
                    color: RISK_META[item.risk_level].fg,
                    fontSize: 12,
                    whiteSpace: 'nowrap',
                  }}
                >
                  {RISK_META[item.risk_level].label}
                </span>
              </li>
            ))}
          </ul>
        </div>
      </Modal>

      <RejectDialog
        open={rejectItem !== null}
        item={rejectItem}
        onClose={() => setRejectItem(null)}
      />

      <EditAdoptModal
        open={editItem !== null}
        item={editItem}
        onClose={() => setEditItem(null)}
        onAdopted={(item) => pushFeedback([{ taskId: item.task_id, title: item.title }])}
      />

      <FeedbackModal
        open={feedbackTargets.length > 0}
        targets={feedbackTargets}
        onClose={() => setFeedbackTargets([])}
      />

      <ReviewDetailDrawer taskId={detailTaskId} onClose={() => setDetailTaskId(null)} />
    </div>
  );
}