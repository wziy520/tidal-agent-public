import { useState } from 'react';
import { Alert, Button, Col, DatePicker, Row, Space } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import dayjs, { type Dayjs } from 'dayjs';
import { PageHeader } from '../components/common/PageHeader';
import { useTidalStatus } from '../hooks/useTidalStatus';
import { useUsageDaily } from '../hooks/useUsage';
import { t } from '../i18n';
import { BudgetAlert } from '../components/usage/BudgetAlert';
import { QuotaPlanCard } from '../components/usage/QuotaPlanCard';
import { UsageDailyTable } from '../components/usage/UsageDailyTable';
import { UsageKpis } from '../components/usage/UsageKpis';
import { UsageTrendChart } from '../components/usage/UsageTrendChart';

const DATE_FORMAT = 'YYYY-MM-DD';

function defaultRange(): [Dayjs, Dayjs] {
  const today = dayjs();
  return [today.subtract(6, 'day'), today];
}

export default function UsagePage() {
  const [range, setRange] = useState<[Dayjs, Dayjs]>(defaultRange);
  const statusQuery = useTidalStatus();
  const usageQuery = useUsageDaily({
    from: range[0].format(DATE_FORMAT),
    to: range[1].format(DATE_FORMAT),
  });
  const rows = usageQuery.data ?? [];
  const quota = statusQuery.data?.quota;

  const refresh = (): void => {
    void usageQuery.refetch();
    void statusQuery.refetch();
  };

  return (
    <div>
      <PageHeader
        title={t('usage.title')}
        subtitle={t('usage.subtitle')}
        actions={
          <Space wrap size={8}>
            <DatePicker.RangePicker
              value={range}
              allowClear={false}
              onChange={(value) => {
                if (value && value[0] && value[1]) setRange([value[0], value[1]]);
              }}
            />
            <Button icon={<ReloadOutlined />} onClick={refresh}>
              {t('common.refresh')}
            </Button>
          </Space>
        }
      />

      <BudgetAlert quota={quota} />

      {usageQuery.isError ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('usage.loadError')}
          action={
            <Button size="small" onClick={() => void usageQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}

      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <UsageKpis rows={rows} loading={usageQuery.isLoading} />
        <Row gutter={[16, 16]}>
          <Col xs={24} lg={16}>
            <UsageTrendChart rows={rows} loading={usageQuery.isLoading} />
          </Col>
          <Col xs={24} lg={8}>
            <QuotaPlanCard quota={quota} loading={statusQuery.isLoading} />
          </Col>
        </Row>
        <UsageDailyTable rows={rows} loading={usageQuery.isLoading} />
      </Space>
    </div>
  );
}