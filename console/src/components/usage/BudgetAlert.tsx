import { Alert } from 'antd';
import type { QuotaSnapshot } from '../../api/types';
import { t } from '../../i18n';

export interface BudgetAlertProps {
  quota?: QuotaSnapshot;
}

interface BudgetBreach {
  label: string;
  ratio: number;
}

/** 预算闸提示：>=80% 预警，>=100% 视为当日计划耗尽。 */
export function BudgetAlert({ quota }: BudgetAlertProps) {
  if (!quota) return null;
  const breaches: BudgetBreach[] = [];
  if (quota.daily_tokens_limit > 0) {
    breaches.push({
      label: t('usage.plan.tokens'),
      ratio: quota.daily_tokens_used / quota.daily_tokens_limit,
    });
  }
  if (quota.daily_cpu_hours_limit > 0) {
    breaches.push({
      label: t('usage.plan.cpu'),
      ratio: quota.daily_cpu_hours_used / quota.daily_cpu_hours_limit,
    });
  }
  const exhausted = breaches.filter((item) => item.ratio >= 1);
  const near = breaches.filter((item) => item.ratio >= 0.8 && item.ratio < 1);
  if (exhausted.length > 0) {
    return (
      <div data-testid="usage-budget-exhausted">
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('usage.budget.exhausted', {
            items: exhausted.map((item) => item.label).join(' / '),
          })}
        />
      </div>
    );
  }
  if (near.length > 0) {
    return (
      <div data-testid="usage-budget-warning">
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('usage.budget.warning', {
            items: near
              .map((item) => `${item.label} ${Math.round(item.ratio * 100)}%`)
              .join(' / '),
          })}
        />
      </div>
    );
  }
  return null;
}