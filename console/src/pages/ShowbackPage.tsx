import { useState } from 'react';
import { Alert, Button, Col, Row, Select, Space } from 'antd';
import { Link } from 'react-router-dom';
import { useAuth } from '../auth/useAuth';
import { PageHeader } from '../components/common/PageHeader';
import { useMetricsSummary } from '../hooks/useMetrics';
import { AdoptionTrendChart } from '../components/showback/AdoptionTrendChart';
import { DepartmentRanking } from '../components/showback/DepartmentRanking';
import { ShowbackKpis } from '../components/showback/ShowbackKpis';
import { t } from '../i18n';

function recentPeriods(count = 6): string[] {
  return Array.from({ length: count }, (_, index) => {
    const now = new Date();
    const date = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - index, 1));
    return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, '0')}`;
  });
}

/** showback 价值看板（Spec 15 §3）：采纳率趋势 + 节省人时 + 部门排行。 */
export default function ShowbackPage() {
  const [period, setPeriod] = useState<string | undefined>(undefined);
  const { hasRole } = useAuth();
  const summaryQuery = useMetricsSummary(period);
  const summary = summaryQuery.data;
  const canExportBilling = hasRole('tenant-admin', 'platform-admin');

  return (
    <div>
      <PageHeader
        title={t('showback.title')}
        subtitle={t('showback.subtitle')}
        actions={
          <Space wrap size={8}>
            <Select
              data-testid="showback-period"
              aria-label={t('showback.period')}
              allowClear
              placeholder={t('showback.period')}
              value={period}
              options={recentPeriods().map((value) => ({ value, label: value }))}
              style={{ width: 140 }}
              onChange={(value?: string) => setPeriod(value)}
            />
            <Button onClick={() => void summaryQuery.refetch()}>{t('common.refresh')}</Button>
            {canExportBilling ? (
              <Link to="/settlements" data-testid="showback-billing-link">
                {t('showback.billing')}
              </Link>
            ) : null}
          </Space>
        }
      />

      {summaryQuery.isError ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('showback.loadError')}
          action={
            <Button size="small" onClick={() => void summaryQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}

      <ShowbackKpis
        adoption={summary?.adoption}
        value={summary?.value}
        loading={summaryQuery.isLoading}
      />

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={10}>
          <AdoptionTrendChart
            data={summary?.adoption.trend ?? []}
            loading={summaryQuery.isLoading}
          />
        </Col>
        <Col xs={24} xl={14}>
          <DepartmentRanking
            departments={summary?.showback.departments ?? []}
            loading={summaryQuery.isLoading}
          />
        </Col>
      </Row>
    </div>
  );
}