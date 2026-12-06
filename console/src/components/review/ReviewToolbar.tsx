import { Button, Checkbox, Input, Select, Typography } from 'antd';
import { ReloadOutlined, SearchOutlined } from '@ant-design/icons';
import {
  SECONDARY_TEXT_COLOR,
  type ReviewSort,
  type ReviewStateFilter,
  type RiskLevel,
} from '../../api/reviewTypes';
import { localizedMeta, t } from '../../i18n';

export interface ReviewToolbarProps {
  state: ReviewStateFilter;
  risk?: RiskLevel;
  sort: ReviewSort;
  selectedCount: number;
  search: string;
  allSelected: boolean;
  loading?: boolean;
  onStateChange: (state: ReviewStateFilter) => void;
  onRiskChange: (risk?: RiskLevel) => void;
  onSortChange: (sort: ReviewSort) => void;
  onSearchChange: (value: string) => void;
  onToggleAll: (checked: boolean) => void;
  onBatchAdopt: () => void;
  onRefresh: () => void;
}

const STATE_OPTIONS: { value: ReviewStateFilter; label: string }[] = localizedMeta([
  { value: 'pending', label: 'reviewState.pending.label' },
  { value: 'adopted', label: 'reviewState.adopted.label' },
  { value: 'adopted_edited', label: 'reviewState.adopted_edited.label' },
  { value: 'rejected', label: 'reviewState.rejected.label' },
  { value: 'all', label: 'review.filter.allStates' },
]);

const RISK_OPTIONS = localizedMeta([
  { value: 'all', label: 'review.filter.allRisk' },
  { value: 'high', label: 'reviewRisk.high.label' },
  { value: 'medium', label: 'reviewRisk.medium.label' },
  { value: 'low', label: 'reviewRisk.low.label' },
]);

const SORT_OPTIONS: { value: ReviewSort; label: string }[] = localizedMeta([
  { value: 'risk', label: 'review.sort.risk' },
  { value: 'created', label: 'review.sort.created' },
]);

/** 审核命令栏：筛选、搜索、全选与批量采纳保持在同一视觉层级。 */
export function ReviewToolbar({
  state,
  risk,
  sort,
  selectedCount,
  search,
  allSelected,
  loading = false,
  onStateChange,
  onRiskChange,
  onSortChange,
  onSearchChange,
  onToggleAll,
  onBatchAdopt,
  onRefresh,
}: ReviewToolbarProps) {
  const pending = state === 'pending';
  return (
    <div className="review-command" role="toolbar" aria-label={t('review.filter.toolbar')}>
      <Select
        data-testid="review-state-filter"
        aria-label={t('review.filter.state')}
        value={state}
        options={STATE_OPTIONS}
        style={{ width: 132 }}
        onChange={(value: ReviewStateFilter) => onStateChange(value)}
      />
      <Select
        data-testid="review-risk-filter"
        aria-label={t('review.filter.risk')}
        value={risk ?? 'all'}
        options={RISK_OPTIONS}
        style={{ width: 124 }}
        onChange={(value: string) =>
          onRiskChange(value === 'all' ? undefined : (value as RiskLevel))
        }
      />
      <Select
        data-testid="review-sort"
        aria-label={t('review.sort.label')}
        value={sort}
        options={SORT_OPTIONS}
        style={{ width: 124 }}
        onChange={(value: ReviewSort) => onSortChange(value)}
      />
      <Input
        className="review-search"
        allowClear
        value={search}
        prefix={<SearchOutlined />}
        placeholder={t('review.filter.searchPlaceholder')}
        aria-label={t('review.filter.search')}
        onChange={(event) => onSearchChange(event.target.value)}
      />
      {pending ? (
        <>
          <Checkbox
            className="review-select-all"
            checked={allSelected}
            indeterminate={selectedCount > 0 && !allSelected}
            onChange={(event) => onToggleAll(event.target.checked)}
          >
            {t('review.selectAll')}
          </Checkbox>
          <span className="review-command__count" aria-live="polite">
            {t('review.selected', { n: selectedCount })}
          </span>
          <Button type="primary" disabled={selectedCount === 0} onClick={onBatchAdopt}>
            {t('review.batchAdopt')}
          </Button>
        </>
      ) : (
        <Typography.Text style={{ color: SECONDARY_TEXT_COLOR, fontSize: 12 }}>
          {t('review.historyHint')}
        </Typography.Text>
      )}
      <span className="review-command__spacer" />
      <Button icon={<ReloadOutlined />} loading={loading} onClick={onRefresh}>
        {t('common.refresh')}
      </Button>
    </div>
  );
}