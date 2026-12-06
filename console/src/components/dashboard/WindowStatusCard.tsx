import { useEffect, useState } from 'react';
import { Alert, Card, Space, Statistic, Typography } from 'antd';
import type { WindowState } from '../../api/types';
import { localizedMap, t } from '../../i18n';
import { formatDateTime, formatDuration } from '../../utils/datetime';
import { MetaTag } from '../common/MetaTag';

export interface WindowStatusCardProps {
  window: WindowState;
  loading?: boolean;
}

const STATE_LABEL: Record<WindowState['state'], string> = localizedMap({
  OPEN: 'dashboard.window.open',
  CLOSED: 'dashboard.window.closed',
  DRAINING: 'dashboard.window.draining',
});

const STATE_TONE: Record<WindowState['state'], 'success' | 'neutral' | 'warning'> = {
  OPEN: 'success',
  CLOSED: 'neutral',
  DRAINING: 'warning',
};

const OVERRIDE_LABEL: Record<WindowState['override'], string> = localizedMap({
  auto: 'dashboard.window.override.auto',
  force_open: 'dashboard.window.override.force_open',
  force_closed: 'dashboard.window.override.force_closed',
});

const STAGE_LABEL: Record<WindowState['state'], string> = localizedMap({
  OPEN: 'dashboard.window.stage.open',
  DRAINING: 'dashboard.window.stage.draining',
  CLOSED: 'dashboard.window.stage.closed',
});

const ADMISSION_LABEL: Record<WindowState['state'], string> = localizedMap({
  OPEN: 'dashboard.window.admit.open',
  DRAINING: 'dashboard.window.admit.draining',
  CLOSED: t('dashboard.window.admit.closed'),
});

const STAGES: WindowState['state'][] = ['OPEN', 'DRAINING', 'CLOSED'];

/** 以服务端 server_time 为基准计算偏移，避免客户端时钟漂移导致倒计时错误（TC-14）。 */
export function remainingMs(window: WindowState, clientNow: number = Date.now()): number {
  const serverNow = Date.parse(window.server_time);
  const target = window.next_transition ? Date.parse(window.next_transition) : Number.NaN;
  if (!Number.isFinite(serverNow) || !Number.isFinite(target)) return 0;
  const offset = serverNow - clientNow;
  return Math.max(0, target - (clientNow + offset));
}

export function WindowStatusCard({ window, loading = false }: WindowStatusCardProps) {
  const [remaining, setRemaining] = useState(() => remainingMs(window));

  useEffect(() => {
    setRemaining(remainingMs(window));
    const timer = setInterval(() => setRemaining(remainingMs(window)), 1000);
    return () => clearInterval(timer);
  }, [window]);

  return (
    <Card
      title={t('dashboard.window.title')}
      loading={loading}
      size="small"
      className="dashboard-window-card"
      style={{ height: '100%' }}
    >
      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        <Space wrap size={8}>
          <MetaTag tone={STATE_TONE[window.state]}>{STATE_LABEL[window.state]}</MetaTag>
          <Typography.Text type="secondary">{OVERRIDE_LABEL[window.override]}</Typography.Text>
        </Space>
        <div className="tide-level" aria-hidden="true" data-state={window.state}>
          <span className="tide-level__wave" />
          <span className="tide-level__label">
            {window.state === 'OPEN'
              ? t('dashboard.window.tide.open')
              : window.state === 'DRAINING'
                ? t('dashboard.window.tide.draining')
                : t('dashboard.window.tide.closed')}
          </span>
        </div>
        <Statistic
          title={
            window.state === 'OPEN' ? t('dashboard.window.nextClose') : t('dashboard.window.nextOpen')
          }
          value={formatDuration(remaining)}
          valueStyle={{ fontVariantNumeric: 'tabular-nums', fontSize: 26 }}
        />
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t('dashboard.window.nextTransition')} · {formatDateTime(window.next_transition)}
        </Typography.Text>

        <div className="window-facts">
          <span>{t('dashboard.window.admission', { value: ADMISSION_LABEL[window.state] })}</span>
          <span>{t('dashboard.window.serverTime', { time: formatDateTime(window.server_time) })}</span>
        </div>

        <ol className="window-stages" aria-label={t('dashboard.window.stagesAria')} data-testid="window-stages">
          {STAGES.map((stage) => (
            <li key={stage} aria-current={window.state === stage ? 'step' : undefined}>
              {STAGE_LABEL[stage]}
            </li>
          ))}
        </ol>

        <span data-testid="window-countdown" className="visually-hidden">
          {formatDuration(remaining)}
        </span>
      </Space>

      {window.state === 'DRAINING' && window.drain_start ? (
        <Alert
          style={{ marginTop: 12 }}
          type="warning"
          showIcon
          message={t('dashboard.window.drainStart', { time: formatDateTime(window.drain_start) })}
          description={t('dashboard.window.drainHint')}
        />
      ) : null}
    </Card>
  );
}