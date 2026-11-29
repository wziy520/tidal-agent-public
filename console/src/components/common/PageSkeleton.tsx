import { Skeleton } from 'antd';
import { t } from '../../i18n';

export function PageSkeleton() {
  return (
    <div style={{ padding: 24 }} aria-busy="true" aria-label={t('common.pageLoading')}>
      <Skeleton active paragraph={{ rows: 2 }} />
      <Skeleton active paragraph={{ rows: 6 }} style={{ marginTop: 24 }} />
    </div>
  );
}