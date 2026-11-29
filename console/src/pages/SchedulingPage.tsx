import { useState } from 'react';
import { Alert, Button, Space, Tabs } from 'antd';
import type { SchedulingPolicy } from '../api/types';
import { useAuth } from '../auth/useAuth';
import { PageHeader } from '../components/common/PageHeader';
import { LiveVolumePanel } from '../components/scheduling/LiveVolumePanel';
import { PauseControls } from '../components/scheduling/PauseControls';
import { PolicyEditor } from '../components/scheduling/PolicyEditor';
import { PageSkeleton } from '../components/common/PageSkeleton';
import {
  usePauseScheduling,
  useResumeScheduling,
  useSaveSchedulingPolicy,
  useSchedulingPolicy,
} from '../hooks/useScheduling';
import { t } from '../i18n';
import { notify } from '../utils/notify';

export default function SchedulingPage() {
  const { user } = useAuth();
  const policyQuery = useSchedulingPolicy();
  const saveMutation = useSaveSchedulingPolicy();
  const pauseMutation = usePauseScheduling();
  const resumeMutation = useResumeScheduling();
  const [savedVersion, setSavedVersion] = useState<number | null>(null);
  const canManage = user?.role === 'platform-admin';
  const policy = policyQuery.data;

  const handleSave = async (next: SchedulingPolicy): Promise<void> => {
    try {
      const saved = await saveMutation.mutateAsync(next);
      setSavedVersion(saved.version);
    } catch {
      // API 层已 toast；保留草稿供修正。
    }
  };

  const runPause = async (
    action: () => Promise<unknown>,
  ): Promise<void> => {
    try {
      await action();
      notify.success(t('scheduling.pause.done'));
    } catch {
      // API 层已 toast。
    }
  };

  const policyTab = policy ? (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <PauseControls
        globalPaused={policy.volume.global_paused}
        pausedTenants={policy.volume.paused_tenants}
        canManage={canManage}
        pending={pauseMutation.isPending || resumeMutation.isPending}
        onPauseGlobal={() => runPause(() => pauseMutation.mutateAsync({ global: true }))}
        onResumeGlobal={() => runPause(() => resumeMutation.mutateAsync({ global: true }))}
        onPauseTenant={(tenant) =>
          runPause(() => pauseMutation.mutateAsync({ tenant_id: tenant }))
        }
        onResumeTenant={(tenant) =>
          runPause(() => resumeMutation.mutateAsync({ tenant_id: tenant }))
        }
      />
      <PolicyEditor
        policy={policy}
        saving={saveMutation.isPending}
        savedVersion={savedVersion}
        onSave={handleSave}
      />
    </Space>
  ) : (
    <PageSkeleton />
  );

  return (
    <div>
      <PageHeader level={2} title={t('scheduling.title')} subtitle={t('scheduling.subtitle')} />

      {policyQuery.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('scheduling.loadError')}
          action={
            <Button size="small" onClick={() => void policyQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
          style={{ marginBottom: 12 }}
        />
      ) : null}

      <Tabs
        defaultActiveKey="policy"
        items={[
          { key: 'policy', label: t('scheduling.tab.policy'), children: policyTab },
          { key: 'live', label: t('scheduling.tab.live'), children: <LiveVolumePanel /> },
        ]}
      />
    </div>
  );
}