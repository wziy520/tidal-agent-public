import { Alert, Button, Card, Col, Progress, Row, Space, Statistic, Table, Tag, Typography } from 'antd';
import type { TableColumnsType } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import type { LiveVolume } from '../../api/types';
import { useLiveVolume } from '../../hooks/useScheduling';
import { t } from '../../i18n';
import { formatNumber, formatPercent, safeRatio } from '../../utils/format';
import { formatTime } from '../../utils/datetime';
import { PageSkeleton } from '../common/PageSkeleton';

interface MetricTileProps {
  testId: string;
  title: string;
  value: number;
  hint?: string;
}

/** 单个指标瓦片：标签 + 近等宽数字 + 可选说明（stat tile 契约）。 */
function MetricTile({ testId, title, value, hint }: MetricTileProps) {
  return (
    <Card size="small" style={{ height: '100%' }}>
      <div data-testid={testId}>
        <Statistic title={title} value={formatNumber(value)} />
      </div>
      {hint ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {hint}
        </Typography.Text>
      ) : null}
    </Card>
  );
}

function headroomTone(headroom: number): { status: 'success' | 'normal' | 'exception'; color: string } {
  if (headroom >= 0.5) return { status: 'success', color: '#52c41a' };
  if (headroom >= 0.25) return { status: 'normal', color: '#faad14' };
  return { status: 'exception', color: '#ff4d4f' };
}

interface TenantRow {
  tenant: string;
  running: number;
  paused: boolean;
}

function buildTenantRows(data: LiveVolume): TenantRow[] {
  const pausedSet = new Set(data.paused_tenants ?? []);
  return Object.entries(data.per_tenant_running)
    .map(([tenant, running]) => ({
      tenant,
      running,
      paused: data.paused || pausedSet.has(tenant),
    }))
    .sort((a, b) => b.running - a.running);
}

const columns = (): TableColumnsType<TenantRow> => [
  { title: t('scheduling.live.tenant'), dataIndex: 'tenant', key: 'tenant' },
  {
    title: t('scheduling.live.runningCount'),
    dataIndex: 'running',
    key: 'running',
    width: 120,
    align: 'right',
    render: (value: number) => formatNumber(value),
  },
  {
    title: t('scheduling.live.paused'),
    dataIndex: 'paused',
    key: 'paused',
    width: 140,
    render: (paused: boolean) =>
      paused ? (
        <Tag color="volcano">{t('scheduling.live.pausedTag')}</Tag>
      ) : (
        <Tag color="green">{t('scheduling.live.runningTag')}</Tag>
      ),
  },
];

export function LiveVolumePanel() {
  const liveQuery = useLiveVolume();
  const data = liveQuery.data;

  if (liveQuery.isLoading && !data) return <PageSkeleton />;

  if (!data) {
    return (
      <Alert
        type="error"
        showIcon
        message={t('scheduling.live.loadError')}
        action={
          <Button size="small" onClick={() => void liveQuery.refetch()}>
            {t('common.retry')}
          </Button>
        }
      />
    );
  }

  const headroom = safeRatio(data.headroom);
  const tone = headroomTone(headroom);
  const updatedAt = liveQuery.dataUpdatedAt
    ? formatTime(new Date(liveQuery.dataUpdatedAt).toISOString())
    : '—';

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Space wrap style={{ width: '100%', justifyContent: 'space-between' }} align="center">
        <div>
          <Typography.Title level={4} style={{ margin: 0 }}>
            {t('scheduling.live.title')}
          </Typography.Title>
          <Typography.Text type="secondary">{t('scheduling.live.subtitle')}</Typography.Text>
        </div>
        <Space>
          <Tag color="geekblue" data-testid="live-policy-version">
            {t('scheduling.live.policyVersion', { version: data.policy_version })}
          </Tag>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {t('scheduling.live.updated', { time: updatedAt })}
          </Typography.Text>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            onClick={() => void liveQuery.refetch()}
          >
            {t('common.refresh')}
          </Button>
        </Space>
      </Space>

      {data.paused ? (
        <Alert
          type="warning"
          showIcon
          data-testid="live-global-paused"
          message={t('scheduling.live.globalPaused')}
        />
      ) : null}

      <Row gutter={[12, 12]}>
        <Col xs={12} md={6}>
          <MetricTile
            testId="live-running"
            title={t('scheduling.live.running')}
            value={data.running}
          />
        </Col>
        <Col xs={12} md={6}>
          <MetricTile
            testId="live-admitted"
            title={t('scheduling.live.admitted')}
            value={data.admitted}
          />
        </Col>
        <Col xs={12} md={6}>
          <MetricTile
            testId="live-queue-depth"
            title={t('scheduling.live.queueDepth')}
            value={data.queue_depth}
          />
        </Col>
        <Col xs={12} md={6}>
          <MetricTile
            testId="live-available-slots"
            title={t('scheduling.live.availableSlots')}
            value={data.available_slots}
            hint={t('scheduling.live.headroomRule')}
          />
        </Col>
      </Row>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={8}>
          <Card size="small" title={t('scheduling.live.headroom')} style={{ height: '100%' }}>
            <Space direction="vertical" size={4} style={{ width: '100%' }}>
              <Typography.Title level={2} style={{ margin: 0 }} data-testid="live-headroom">
                {formatPercent(headroom)}
              </Typography.Title>
              <Progress
                percent={Math.round(headroom * 100)}
                status={tone.status}
                strokeColor={tone.color}
                trailColor="rgba(14, 116, 144, 0.12)"
                showInfo={false}
                aria-label={t('scheduling.live.headroom')}
              />
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {t('scheduling.live.headroomRule')}
              </Typography.Text>
            </Space>
          </Card>
        </Col>
        <Col xs={24} lg={16}>
          <Card size="small" title={t('scheduling.live.perTenant')} style={{ height: '100%' }}>
            <Table<TenantRow>
              rowKey="tenant"
              size="small"
              columns={columns()}
              dataSource={buildTenantRows(data)}
              pagination={false}
              scroll={{ y: 240 }}
            />
          </Card>
        </Col>
      </Row>
    </Space>
  );
}