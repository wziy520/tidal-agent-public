import { Card, Col, Row, Statistic, Typography } from 'antd';
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  LoginOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons';
import type { QueueSummary } from '../../api/types';
import { t } from '../../i18n';
import { formatNumber } from '../../utils/format';
import { CHART_COLORS } from '../../styles/tokens';

export interface QueueSummaryCardsProps {
  summary: QueueSummary;
  loading?: boolean;
}

interface TrendProps {
  delta: number | undefined;
}

function Trend({ delta }: TrendProps) {
  if (delta === undefined) {
    return <span className="kpi-sub">{t('dashboard.queue.todayTotal')}</span>;
  }
  const arrow = delta > 0 ? '↑' : delta < 0 ? '↓' : '→';
  const color = delta > 0 ? CHART_COLORS.danger : delta < 0 ? CHART_COLORS.secondary : undefined;
  return (
    <Typography.Text className="kpi-sub" style={color ? { color } : undefined}>
      {t('dashboard.queue.trend', { value: `${arrow} ${Math.abs(delta)}` })}
    </Typography.Text>
  );
}

/** 四张 KPI 卡结构统一：主数值 + 环比或“今日累计”副文本，避免留白。 */
export function QueueSummaryCards({ summary, loading = false }: QueueSummaryCardsProps) {
  const cards = [
    {
      key: 'queued',
      title: t('dashboard.queue.queued'),
      value: summary.queued,
      delta: summary.queued_delta,
      icon: <ClockCircleOutlined />,
    },
    {
      key: 'running',
      title: t('dashboard.queue.running'),
      value: summary.running,
      delta: summary.running_delta,
      icon: <ThunderboltOutlined />,
    },
    {
      key: 'admitted',
      title: t('dashboard.queue.admitted'),
      value: summary.admitted_today,
      delta: undefined,
      icon: <LoginOutlined />,
    },
    {
      key: 'completed',
      title: t('dashboard.queue.completed'),
      value: summary.completed_today,
      delta: undefined,
      icon: <CheckCircleOutlined />,
    },
  ];
  return (
    <Row gutter={[12, 12]} data-testid="queue-summary" style={{ height: '100%' }}>
      {cards.map((card) => (
        <Col key={card.key} xs={12} md={12} style={{ display: 'flex' }}>
          <Card
            size="small"
            loading={loading}
            className={`dashboard-kpi-card dashboard-kpi-card--${card.key}`}
            style={{ width: '100%' }}
          >
            <Statistic
              title={
                <span className="kpi-title">
                  <span className="kpi-icon" aria-hidden="true">
                    {card.icon}
                  </span>
                  {card.title}
                </span>
              }
              value={formatNumber(card.value)}
            />
            <Trend delta={card.delta} />
          </Card>
        </Col>
      ))}
    </Row>
  );
}