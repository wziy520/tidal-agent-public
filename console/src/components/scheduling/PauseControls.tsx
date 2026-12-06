import { useState } from 'react';
import { Alert, Button, Card, Input, Popconfirm, Space, Tag, Typography } from 'antd';
import { PauseCircleOutlined, PlayCircleOutlined } from '@ant-design/icons';
import { t } from '../../i18n';

export interface PauseControlsProps {
  globalPaused: boolean;
  pausedTenants: string[];
  canManage: boolean;
  pending?: boolean;
  onPauseGlobal: () => void | Promise<void>;
  onResumeGlobal: () => void | Promise<void>;
  onPauseTenant: (tenant: string) => void | Promise<void>;
  onResumeTenant: (tenant: string) => void | Promise<void>;
}

/** 全局/按租户暂停与恢复（12 §2：暂停=停止准入，可选 drain）。 */
export function PauseControls({
  globalPaused,
  pausedTenants,
  canManage,
  pending = false,
  onPauseGlobal,
  onResumeGlobal,
  onPauseTenant,
  onResumeTenant,
}: PauseControlsProps) {
  const [tenant, setTenant] = useState('');

  const pauseTenant = (): void => {
    const trimmed = tenant.trim();
    if (!trimmed) return;
    void onPauseTenant(trimmed);
    setTenant('');
  };

  return (
    <Card size="small" title={t('scheduling.pause.title')}>
      <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 8 }}>
        {t('scheduling.pause.hint')}
      </Typography.Text>

      {globalPaused ? (
        <Alert
          type="warning"
          showIcon
          message={t('scheduling.live.globalPaused')}
          data-testid="policy-global-paused"
          style={{ marginBottom: 12 }}
        />
      ) : null}

      <Space wrap size={[12, 8]} align="center">
        {globalPaused ? (
          <Popconfirm
            title={t('scheduling.pause.resumeConfirm')}
            okText={t('common.confirm')}
            cancelText={t('common.cancel')}
            onConfirm={() => void onResumeGlobal()}
          >
            <Button
              type="primary"
              icon={<PlayCircleOutlined />}
              aria-label={t('scheduling.pause.globalResume')}
              loading={pending}
              disabled={!canManage}
            >
              {t('scheduling.pause.globalResume')}
            </Button>
          </Popconfirm>
        ) : (
          <Popconfirm
            title={t('scheduling.pause.globalConfirm')}
            description={t('scheduling.pause.globalConfirmDesc')}
            okText={t('common.confirm')}
            cancelText={t('common.cancel')}
            onConfirm={() => void onPauseGlobal()}
          >
            <Button
              danger
              icon={<PauseCircleOutlined />}
              aria-label={t('scheduling.pause.global')}
              loading={pending}
              disabled={!canManage}
            >
              {t('scheduling.pause.global')}
            </Button>
          </Popconfirm>
        )}

        <Space.Compact>
          <Input
            aria-label={t('scheduling.pause.tenantIdAria')}
            value={tenant}
            placeholder={t('scheduling.pause.tenantPlaceholder')}
            onChange={(event) => setTenant(event.target.value)}
            onPressEnter={pauseTenant}
            disabled={!canManage}
            style={{ width: 200 }}
          />
          <Button
            onClick={pauseTenant}
            loading={pending}
            disabled={!canManage || tenant.trim() === ''}
          >
            {t('scheduling.pause.tenant')}
          </Button>
        </Space.Compact>
      </Space>

      <div style={{ marginTop: 12 }}>
        <Typography.Text type="secondary" style={{ marginRight: 8 }}>
          {t('scheduling.pause.pausedTenants')}:
        </Typography.Text>
        {pausedTenants.length === 0 ? (
          <Typography.Text type="secondary">{t('scheduling.pause.none')}</Typography.Text>
        ) : (
          <Space size={[4, 4]} wrap>
            {pausedTenants.map((item) => (
              <Tag key={item} color="volcano" style={{ marginInlineEnd: 0 }}>
                <Space size={4}>
                  <span>{item}</span>
                  <Button
                    type="link"
                    size="small"
                    aria-label={t('scheduling.pause.resumeTenant', { tenant: item })}
                    onClick={() => void onResumeTenant(item)}
                    style={{ padding: 0, height: 'auto' }}
                    disabled={!canManage}
                  >
                    {t('scheduling.pause.resume')}
                  </Button>
                </Space>
              </Tag>
            ))}
          </Space>
        )}
      </div>
    </Card>
  );
}