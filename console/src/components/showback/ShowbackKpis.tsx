import type { ReactNode } from 'react';
import { Card, Col, Row, Statistic, Typography } from 'antd';
import type { AdoptionMetrics, ValueMetrics } from '../../api/reviewTypes';
import { t } from '../../i18n';

export interface ShowbackKpisProps {
  adoption?: AdoptionMetrics;
  value?: ValueMetrics;
  loading?: boolean;
}

function KpiCard({
  title,
  hint,
  testId,
  loading,
  children,
}: {
  title: string;
  hint: string;
  testId: string;
  loading: boolean;
  children: ReactNode;
}) {
  return (
    <Card size="small" loading={loading} style={{ height: '100%' }}>
      <div data-testid={testId}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {title}
        </Typography.Text>
        <div>{children}</div>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {hint}
        </Typography.Text>
      </div>
    </Card>
  );
}

/** showback KPI：采纳率 / 节省人时 / 任务数 / 质量均分。 */
export function ShowbackKpis({ adoption, value, loading = false }: ShowbackKpisProps) {
  const ready = adoption !== undefined && value !== undefined;

  return (
    <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
      <Col xs={24} sm={12} xl={6}>
        {ready ? (
          <KpiCard
            title={t('showback.kpi.adoptionRate')}
            hint={t('showback.kpi.adoptionHint')}
            testId="kpi-adoption-rate"
            loading={loading}
          >
            <Statistic
              value={Math.round(adoption.adoption_rate * 100)}
              suffix="%"
              valueStyle={{ fontSize: 28 }}
            />
          </KpiCard>
        ) : (
          <Card size="small" loading />
        )}
      </Col>
      <Col xs={24} sm={12} xl={6}>
        {ready ? (
          <KpiCard
            title={t('showback.kpi.timeSaved')}
            hint={t('showback.kpi.timeSavedHint')}
            testId="kpi-time-saved"
            loading={loading}
          >
            <Statistic
              value={value.time_saved_hours}
              precision={1}
              suffix={t('showback.kpi.unitHours')}
              valueStyle={{ fontSize: 28 }}
            />
          </KpiCard>
        ) : (
          <Card size="small" loading />
        )}
      </Col>
      <Col xs={24} sm={12} xl={6}>
        {ready ? (
          <KpiCard
            title={t('showback.kpi.taskCount')}
            hint={t('showback.kpi.taskCountHint')}
            testId="kpi-task-count"
            loading={loading}
          >
            <Statistic value={value.task_count} valueStyle={{ fontSize: 28 }} />
          </KpiCard>
        ) : (
          <Card size="small" loading />
        )}
      </Col>
      <Col xs={24} sm={12} xl={6}>
        {ready ? (
          <KpiCard
            title={t('showback.kpi.qualityAvg')}
            hint={t('showback.kpi.qualityHint')}
            testId="kpi-quality-avg"
            loading={loading}
          >
            <Statistic
              value={value.quality_avg}
              precision={1}
              suffix={t('showback.kpi.unitScore')}
              valueStyle={{ fontSize: 28 }}
            />
          </KpiCard>
        ) : (
          <Card size="small" loading />
        )}
      </Col>
    </Row>
  );
}