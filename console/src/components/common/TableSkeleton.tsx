import { Skeleton } from 'antd';
import { t } from '../../i18n';

export interface TableSkeletonProps {
  rows?: number;
  label?: string;
}

/**
 * 表格式加载骨架：保持页面高度稳定，替代居中 Spin 与 Table loading 叠层。
 */
export function TableSkeleton({ rows = 5, label }: TableSkeletonProps) {
  return (
    <div
      className="table-skeleton"
      role="status"
      aria-busy="true"
      aria-label={label ?? t('common.loading')}
      data-testid="table-skeleton"
    >
      <Skeleton active title={false} paragraph={{ rows }} />
    </div>
  );
}