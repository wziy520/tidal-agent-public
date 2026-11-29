import { useState } from 'react';
import { Alert, Button, Col, Row, Space, Typography } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import { PageHeader } from '../components/common/PageHeader';
import { HeadroomGauge } from '../components/dashboard/HeadroomGauge';
import { MarginBars } from '../components/dashboard/MarginBars';
import { QueueSummaryCards } from '../components/dashboard/QueueSummaryCards';
import { TenantUsageTop, type UsageMetric } from '../components/dashboard/TenantUsageTop';
import { ThroughputChart, type ThroughputWindow } from '../components/dashboard/ThroughputChart';
import { WindowStatusCard } from '../components/dashboard/WindowStatusCard';
import { PageSkeleton } from '../components/common/PageSkeleton';
import { useThroughput, useThroughputFallback, useTidalStatus, useUsageTop } from '../hooks/useTidalStatus';
import { t } from '../i18n';
import { formatTime } from '../utils/datetime';

export default function DashboardPage() {
  const [window, setWindow] = useState<ThroughputWindow>('1h');
  const [metric, setMetric] = useState<UsageMetric>('cpu_hours');
  const statusQuery = useTidalStatus();
  const throughputQuery = useThroughput(window);
  const fallbackPoints = useThroughputFallback(statusQuery.data);
  const usageQuery = useUsageTop(metric);

  const status = statusQuery.data;

  if (statusQuery.isLoading && !status) return <PageSkeleton />;

  if (!status) {
    return (
      <div>
        <Typography.Title level={3}>{t('dashboard.title')}</Typography.Title>
        <Alert
          type="error"
          showIcon
          message={t('dashboard.loadError', { time: '—' })}
          action={
            <Button size="small" onClick={() => void statusQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      </div>
    );
  }

  const lastUpdated = statusQuery.dataUpdatedAt
    ? formatTime(new Date(statusQuery.dataUpdatedAt).toISOString())
    : '—';
  const realtime = throughputQuery.isError;
  const chartData = throughputQuery.data ?? (realtime ? fallbackPoints : []);

  return (
    <div className="dashboard-page">
      <PageHeader
        title={t('dashboard.title')}
        subtitle={t('dashboard.subtitle')}
        actions={
          <Space size={8} wrap>
            <span className="dashboard-live" aria-live="polite">
              <span className="app-topbar__dot" aria-hidden="true" />
              {t('dashboard.lastUpdated', { time: lastUpdated })}
            </span>
            <Button
              icon={<ReloadOutlined />}
              size="small"
              loading={statusQuery.isFetching && !statusQuery.isLoading}
              onClick={() => void statusQuery.refetch()}
            >
              {t('common.refresh')}
            </Button>
          </Space>
        }
      />

      {statusQuery.isError ? (
        <Alert
          type="warning"
          showIcon
          message={t('dashboard.loadError', { time: lastUpdated })}
        />
      ) : null}

      {status.window.state === 'DRAINING' ? (
        <Alert type="warning" showIcon message={t('dashboard.drainingBanner')} />
      ) : status.window.state === 'CLOSED' ? (
        <Alert type="info" showIcon message={t('dashboard.closedBanner')} />
      ) : null}

      <div className="page-stack" aria-busy={statusQuery.isFetching}>
        <Row gutter={[16, 16]} align="stretch">
          <Col xs={24} lg={9}>
            <WindowStatusCard window={status.window} />
          </Col>
          <Col xs={24} lg={8}>
            <HeadroomGauge snapshot={status.headroom} />
          </Col>
          <Col xs={24} lg={7}>
            <QueueSummaryCards summary={status.summary} />
          </Col>
        </Row>

        <Row gutter={[16, 16]} align="stretch">
          <Col xs={24} lg={10}>
            <MarginBars margins={status.headroom.margins} thresholds={status.headroom.pool_thresholds} />
          </Col>
          <Col xs={24} lg={14}>
            <ThroughputChart
              data={chartData}
              loading={throughputQuery.isLoading}
              window={window}
              onWindowChange={setWindow}
              realtime={realtime}
            />
          </Col>
        </Row>

        <TenantUsageTop
          rows={usageQuery.data ?? []}
          metric={metric}
          onMetricChange={setMetric}
          loading={usageQuery.isLoading}
          forbidden={usageQuery.isError}
        />
      </div>
    </div>
  );
}