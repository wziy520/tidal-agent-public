import { Space, Tag, Timeline, Typography } from 'antd';
import { SETTLEMENT_STATE_META, type SettlementEvent } from '../../api/types';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';

export interface SettlementTimelineProps {
  events: SettlementEvent[];
  loading?: boolean;
}

function transitionLabel(event: SettlementEvent): string {
  const toLabel = SETTLEMENT_STATE_META[event.to_state].label;
  if (!event.from_state) {
    return t('settlements.transition', { from: t('settlements.created'), to: toLabel });
  }
  return t('settlements.transition', {
    from: SETTLEMENT_STATE_META[event.from_state].label,
    to: toLabel,
  });
}

/** 结算状态登记时间线（D-016：每次状态变更都留痕）。 */
export function SettlementTimeline({ events, loading = false }: SettlementTimelineProps) {
  if (loading) {
    return <Typography.Text type="secondary">{t('common.loading')}</Typography.Text>;
  }
  if (events.length === 0) {
    return <Typography.Text type="secondary">{t('settlements.timelineEmpty')}</Typography.Text>;
  }

  const ordered = [...events].sort((a, b) => a.ts.localeCompare(b.ts));
  return (
    <Timeline
      items={ordered.map((event) => ({
        color: SETTLEMENT_STATE_META[event.to_state].timelineColor,
        children: (
          <Space direction="vertical" size={0}>
            <Space wrap size={8}>
              <Typography.Text strong>{transitionLabel(event)}</Typography.Text>
              <Tag color={SETTLEMENT_STATE_META[event.to_state].color}>
                {SETTLEMENT_STATE_META[event.to_state].label}
              </Tag>
            </Space>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {event.actor} · {formatDateTime(event.ts)}
            </Typography.Text>
          </Space>
        ),
      }))}
    />
  );
}