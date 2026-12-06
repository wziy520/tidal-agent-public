import { Alert, Button, Form, Input, Select, Space } from 'antd';
import {
  CREDENTIAL_PURPOSES,
  CREDENTIAL_PURPOSE_META,
  type CredentialCreate,
  type CredentialPurpose,
} from '../../api/types';
import { localizedMeta, t } from '../../i18n';

export interface CredentialFormProps {
  submitting?: boolean;
  onSubmit: (payload: CredentialCreate) => Promise<void> | void;
}

interface CredentialFormValues {
  purpose: CredentialPurpose;
  host: string;
  repo?: string;
  branch?: string;
  secret: string;
  ttl_s: number;
}

const HOST_PATTERN = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$/i;

const TTL_OPTIONS = localizedMeta([
  { value: 3_600, label: 'credentials.ttl.hour' },
  { value: 86_400, label: 'credentials.ttl.day' },
  { value: 604_800, label: 'credentials.ttl.week' },
  { value: 2_592_000, label: 'credentials.ttl.month' },
]);

function trimmed(value: string | undefined): string | undefined {
  const next = value?.trim();
  return next ? next : undefined;
}

export function CredentialForm({ submitting = false, onSubmit }: CredentialFormProps) {
  const [form] = Form.useForm<CredentialFormValues>();

  const handleFinish = async (values: CredentialFormValues): Promise<void> => {
    const scope: Record<string, unknown> = {};
    const repo = trimmed(values.repo);
    const branch = trimmed(values.branch);
    if (repo) scope.repo = repo;
    if (branch) scope.branch = branch;
    try {
      await onSubmit({
        purpose: values.purpose,
        host: values.host.trim(),
        scope,
        secret: values.secret,
        ttl_s: values.ttl_s,
      });
      form.resetFields();
    } catch {
      // API 层已 toast；保留输入便于修正
    }
  };

  return (
    <Form<CredentialFormValues>
      form={form}
      layout="vertical"
      initialValues={{ purpose: 'git_push', branch: 'main', ttl_s: 86_400 }}
      onFinish={(values) => void handleFinish(values)}
      scrollToFirstError={{ block: 'center' }}
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message={t('credentials.hostHint')}
      />

      <Form.Item
        name="purpose"
        label={t('credentials.purpose')}
        rules={[{ required: true, message: t('form.required') }]}
      >
        <Select
          options={CREDENTIAL_PURPOSES.map((purpose) => ({
            value: purpose,
            label: CREDENTIAL_PURPOSE_META[purpose].label,
          }))}
        />
      </Form.Item>

      <Form.Item
        name="host"
        label={t('credentials.host')}
        rules={[
          { required: true, message: t('credentials.hostRequired') },
          { pattern: HOST_PATTERN, message: t('credentials.hostInvalid') },
        ]}
      >
        <Input placeholder={t('credentials.hostPlaceholder')} autoComplete="off" />
      </Form.Item>

      <Space size={16} style={{ width: '100%' }} align="start" wrap>
        <Form.Item
          name="repo"
          label={t('credentials.repo')}
          style={{ minWidth: 260 }}
          dependencies={['purpose']}
          rules={[
            ({ getFieldValue }) => ({
              validator: async (_rule, value: string | undefined) => {
                const purpose = getFieldValue('purpose') as CredentialPurpose | undefined;
                const requiresRepo = purpose === 'git_push' || purpose === 'git_clone';
                if (requiresRepo && !trimmed(value)) {
                  throw new Error(t('credentials.repoRequired'));
                }
              },
            }),
          ]}
        >
          <Input placeholder={t('credentials.repoPlaceholder')} autoComplete="off" />
        </Form.Item>
        <Form.Item name="branch" label={t('credentials.branch')} style={{ minWidth: 220 }}>
          <Input placeholder={t('credentials.branchPlaceholder')} autoComplete="off" />
        </Form.Item>
      </Space>

      <Form.Item
        name="secret"
        label={t('credentials.secret')}
        extra={t('credentials.secretNotice')}
        rules={[
          { required: true, message: t('credentials.secretRequired') },
          { min: 8, message: t('credentials.secretMin') },
        ]}
      >
        <Input.Password
          placeholder={t('credentials.secretPlaceholder')}
          autoComplete="new-password"
        />
      </Form.Item>

      <Form.Item
        name="ttl_s"
        label={t('credentials.ttl')}
        rules={[{ required: true, message: t('form.required') }]}
      >
        <Select options={TTL_OPTIONS} style={{ width: 200 }} />
      </Form.Item>

      <Button type="primary" htmlType="submit" loading={submitting}>
        {submitting ? t('credentials.registering') : t('credentials.register')}
      </Button>
    </Form>
  );
}