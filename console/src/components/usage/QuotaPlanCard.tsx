import { Card, Progress, Space, Typography } from 'antd';
import type { QuotaSnapshot } from '../../api/types';
import { t } from '../../i18n';
import { formatNumber, safeRatio } from '../../utils/format';

export interface QuotaPlanCardProps {
  quota?: QuotaSnapshot;
  loading?: boolean;
}

interface PlanMeterProps {
  label: string;
  used: number;
  limit: number;
  format: (value: number) => string;
  testId: string;
}

function PlanMeter({ label, used, limit, format, testId }: PlanMeterProps) {
  const ratio = limit > 0 ? safeRatio(used / limit) : 0;
  const percent = Math.round(ratio * 100);
  const status = percent >= 100 ? 'exception' : percent >= 80 ? 'active' : 'normal';
  return (
    <Space direction="vertical" size={2} style={{ width: '100%' }} data-testid={testId}>
      <Space style={{ width: '100%', justifyContent: 'space-between' }}>
        <Typography.Text>{label}</Typography.Text>
        <Typography.Text type={percent >= 80 ? 'warning' : 'secondary'}>
          {format(used)} / {limit > 0 ? format(limit) : '—'}
        </Typography.Text>
      </Space>
      <Progress percent={percent} status={status} size="small" />
    </Space>
  );
}

/** 租户「计划」视图：每日 token / CPU·h / 并发配额 vs 实际消耗。 */
export function QuotaPlanCard({ quota, loading = false }: QuotaPlanCardProps) {
  return (
    <Card title={t('usage.plan.title')} size="small" loading={loading} style={{ height: '100%' }}>
      {quota ? (
        <Space direction="vertical" size={14} style={{ width: '100%' }}>
          <PlanMeter
            testId="usage-plan-tokens"
            label={t('usage.plan.tokens')}
            used={quota.daily_tokens_used}
            limit={quota.daily_tokens_limit}
            format={formatNumber}
          />
          <PlanMeter
            testId="usage-plan-cpu"
            label={t('usage.plan.cpu')}
            used={quota.daily_cpu_hours_used}
            limit={quota.daily_cpu_hours_limit}
            format={(value) => `${value.toFixed(2)} CPU·h`}
          />
          <Space style={{ width: '100%', justifyContent: 'space-between' }}>
            <Typography.Text>{t('usage.plan.concurrent')}</Typography.Text>
            <Typography.Text type="secondary">
              {formatNumber(quota.max_concurrent)}
            </Typography.Text>
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {t('usage.plan.hint')}
          </Typography.Text>
        </Space>
      ) : (
        <Typography.Text type="secondary">{t('usage.plan.empty')}</Typography.Text>
      )}
    </Card>
  );
}