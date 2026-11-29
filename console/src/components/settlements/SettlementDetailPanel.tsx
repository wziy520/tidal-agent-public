import { Alert, Space, Typography } from 'antd';
import type { SettlementRecord } from '../../api/types';
import { useSettlementEvents } from '../../hooks/useSettlements';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';
import { SettlementTimeline } from './SettlementTimeline';

export interface SettlementDetailPanelProps {
  settlement: SettlementRecord;
}

export function SettlementDetailPanel({ settlement }: SettlementDetailPanelProps) {
  const query = useSettlementEvents(settlement.id);

  return (
    <Space direction="vertical" size={8} style={{ width: '100%' }}>
      <Typography.Text type="secondary">
        {t('settlements.confirmedBy')}：{settlement.confirmed_by ?? t('common.none')} ·{' '}
        {t('settlements.settledAt')}：{formatDateTime(settlement.settled_at)}
      </Typography.Text>
      {query.isError ? (
        <Alert type="warning" showIcon message={t('settlements.loadError')} />
      ) : (
        <SettlementTimeline events={query.data ?? []} loading={query.isLoading} />
      )}
    </Space>
  );
}