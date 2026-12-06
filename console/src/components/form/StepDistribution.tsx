import { Button, Form, Input, Select, Space, Switch, Typography } from 'antd';
import { DISTRIBUTION_KIND_META, type DistributionKind } from '../../api/types';
import { t } from '../../i18n';

export interface StepDistributionProps {
  onBack: () => void;
  onNext: () => void;
}

const KIND_OPTIONS: { value: DistributionKind; label: string }[] = (
  ['git_push', 'file_sync', 'webhook', 'console'] as DistributionKind[]
).map((kind) => ({ value: kind, label: DISTRIBUTION_KIND_META[kind].label }));

function pathPrefixValidator(_rule: unknown, value: string | undefined): Promise<void> {
  if (!value) return Promise.resolve();
  const normalized = value.trim();
  if (normalized.startsWith('/') || normalized.includes('..')) {
    return Promise.reject(new Error(t('wizard.distributionPathPrefixInvalid')));
  }
  return Promise.resolve();
}

function webhookValidator(_rule: unknown, value: string | undefined): Promise<void> {
  if (!value) return Promise.resolve();
  try {
    const url = new URL(value);
    if (url.protocol === 'http:' || url.protocol === 'https:') return Promise.resolve();
  } catch {
    // 落到统一错误
  }
  return Promise.reject(new Error(t('wizard.distributionWebhookInvalid')));
}

function GitPushFields() {
  return (
    <>
      <Form.Item
        name="distribution_host"
        label={t('wizard.distributionHost')}
        rules={[{ required: true, message: t('wizard.distributionHostRequired') }]}
      >
        <Input placeholder="git.example.com" autoComplete="off" />
      </Form.Item>
      <Space size={16} align="start" wrap style={{ width: '100%' }}>
        <Form.Item
          name="distribution_repo"
          label={t('wizard.distributionRepo')}
          style={{ minWidth: 260 }}
          rules={[{ required: true, message: t('wizard.distributionRepoRequired') }]}
        >
          <Input placeholder="team/payments" autoComplete="off" />
        </Form.Item>
        <Form.Item
          name="distribution_branch"
          label={t('wizard.distributionBranch')}
          style={{ minWidth: 200 }}
          rules={[{ required: true, message: t('wizard.distributionBranchRequired') }]}
        >
          <Input placeholder="main" autoComplete="off" />
        </Form.Item>
      </Space>
      <Space size={16} align="start" wrap style={{ width: '100%' }}>
        <Form.Item
          name="distribution_create_mr"
          label={t('wizard.distributionCreateMr')}
          valuePropName="checked"
        >
          <Switch />
        </Form.Item>
        <Form.Item name="distribution_mr_title" label={t('wizard.distributionMrTitle')} style={{ minWidth: 300 }}>
          <Input placeholder={t('wizard.distributionPlaceholder')} autoComplete="off" />
        </Form.Item>
      </Space>
    </>
  );
}

/** 向导第 4 步：结果分发目标（git_push / file_sync / webhook / console）+ 上下文引用。 */
export function StepDistribution({ onBack, onNext }: StepDistributionProps) {
  const form = Form.useFormInstance();
  const kind = Form.useWatch('distribution_kind', form) as DistributionKind | undefined;

  return (
    <div>
      <Typography.Paragraph type="secondary">{t('wizard.distributionHint')}</Typography.Paragraph>

      <Form.Item name="distribution_kind" label={t('wizard.distributionKind')}>
        <Select
          allowClear
          placeholder={t('wizard.distributionNone')}
          options={KIND_OPTIONS}
          style={{ maxWidth: 320 }}
        />
      </Form.Item>

      {kind === 'git_push' ? <GitPushFields /> : null}

      {kind === 'file_sync' ? (
        <Form.Item
          name="distribution_path_prefix"
          label={t('wizard.distributionPathPrefix')}
          rules={[
            { required: true, message: t('wizard.distributionPathPrefixRequired') },
            { validator: pathPrefixValidator },
          ]}
        >
          <Input placeholder="users/u-employee/nightly" autoComplete="off" />
        </Form.Item>
      ) : null}

      {kind === 'webhook' ? (
        <Form.Item
          name="distribution_webhook_url"
          label={t('wizard.distributionWebhook')}
          rules={[
            { required: true, message: t('wizard.distributionWebhookRequired') },
            { validator: webhookValidator },
          ]}
        >
          <Input placeholder="https://webhook.example.com/tidal" autoComplete="off" />
        </Form.Item>
      ) : null}

      <Space>
        <Button onClick={onBack}>{t('common.previous')}</Button>
        <Button type="primary" onClick={onNext}>
          {t('common.next')}
        </Button>
      </Space>
    </div>
  );
}