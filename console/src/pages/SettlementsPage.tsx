import { useState } from 'react';
import { Alert, Button, Select, Space } from 'antd';
import type { Role, SettlementRecord } from '../api/types';
import type { SettlementAction } from '../api/settlements';
import { useAuth } from '../auth/useAuth';
import { PageHeader } from '../components/common/PageHeader';
import { SettlementChargebackModal } from '../components/settlements/SettlementChargebackModal';
import { SettlementDetailPanel } from '../components/settlements/SettlementDetailPanel';
import { SettlementTable } from '../components/settlements/SettlementTable';
import {
  useGenerateChargeback,
  useGenerateSettlement,
  useSettlementTransition,
  useSettlements,
} from '../hooks/useSettlements';
import { t } from '../i18n';
import { notify } from '../utils/notify';

function currentPeriod(): string {
  const now = new Date();
  return `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, '0')}`;
}

function recentPeriods(count = 12): string[] {
  return Array.from({ length: count }, (_, index) => {
    const now = new Date();
    const date = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - index, 1));
    return `${date.getUTCFullYear()}-${String(date.getUTCMonth() + 1).padStart(2, '0')}`;
  });
}

export default function SettlementsPage() {
  const { user } = useAuth();
  const role: Role = user?.role ?? 'employee';
  const [period, setPeriod] = useState<string | undefined>(undefined);
  const [actingKey, setActingKey] = useState<string | null>(null);
  const [chargebackOpen, setChargebackOpen] = useState(false);
  const [chargebackPeriod, setChargebackPeriod] = useState<string | undefined>(undefined);
  const settlementsQuery = useSettlements(period);
  const generateMutation = useGenerateSettlement();
  const chargebackMutation = useGenerateChargeback();
  const transitionMutation = useSettlementTransition();

  // Read-only BU allocation summary (AUD-30) under the value dashboard.
  const openChargeback = (): void => {
    const target = period ?? currentPeriod();
    setChargebackPeriod(target);
    setChargebackOpen(true);
    chargebackMutation.reset();
    chargebackMutation.mutate(target);
  };

  const handleGenerate = async (): Promise<void> => {
    try {
      await generateMutation.mutateAsync({ period: period ?? currentPeriod() });
      notify.success(t('settlements.generateDone'));
    } catch {
      // API 层已 toast
    }
  };

  const handleTransition = async (
    record: SettlementRecord,
    action: SettlementAction,
  ): Promise<void> => {
    setActingKey(`${record.id}:${action}`);
    try {
      await transitionMutation.mutateAsync({ id: record.id, action });
      notify.success(
        action === 'confirm'
          ? t('settlements.confirmDone')
          : action === 'settle'
            ? t('settlements.settleDone')
            : t('settlements.disputeDone'),
      );
    } catch {
      // API 层已 toast
    } finally {
      setActingKey(null);
    }
  };

  return (
    <div>
      <PageHeader
        title={t('settlements.title')}
        subtitle={t('settlements.subtitle')}
        actions={
          <Space wrap size={8}>
            <Select
              allowClear
              aria-label={t('settlements.periodFilter')}
              placeholder={t('settlements.allPeriods')}
              value={period}
              onChange={(value?: string) => setPeriod(value)}
              options={recentPeriods().map((value) => ({ value, label: value }))}
              style={{ width: 150 }}
            />
            <Button onClick={() => void settlementsQuery.refetch()}>{t('common.refresh')}</Button>
            {role === 'platform-admin' ? (
              <>
                <Button loading={chargebackMutation.isPending} onClick={openChargeback}>
                  {t('settlements.chargeback.action')}
                </Button>
                <Button
                  type="primary"
                  loading={generateMutation.isPending}
                  onClick={() => void handleGenerate()}
                >
                  {generateMutation.isPending ? t('settlements.generating') : t('settlements.generate')}
                </Button>
              </>
            ) : null}
          </Space>
        }
      />

      {settlementsQuery.isError ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('settlements.loadError')}
          action={
            <Button size="small" onClick={() => void settlementsQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}

      <SettlementTable
        settlements={settlementsQuery.data ?? []}
        role={role}
        loading={settlementsQuery.isLoading}
        actingKey={actingKey}
        onConfirm={(record) => void handleTransition(record, 'confirm')}
        onSettle={(record) => void handleTransition(record, 'settle')}
        onDispute={(record) => void handleTransition(record, 'dispute')}
        renderDetail={(record) => <SettlementDetailPanel settlement={record} />}
      />
      <SettlementChargebackModal
        open={chargebackOpen}
        period={chargebackPeriod ?? currentPeriod()}
        result={chargebackMutation.data}
        loading={chargebackMutation.isPending}
        failed={chargebackMutation.isError}
        onRetry={() => {
          if (chargebackPeriod) {
            chargebackMutation.reset();
            chargebackMutation.mutate(chargebackPeriod);
          }
        }}
        onClose={() => setChargebackOpen(false)}
      />
    </div>
  );
}