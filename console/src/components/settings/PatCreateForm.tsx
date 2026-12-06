import { Button, Form, Input, Select, Space, Typography } from 'antd';
import {
  PAT_SCOPES,
  type PatScope,
  type PersonalAccessTokenCreate,
} from '../../api/types';
import { localizedMeta, t } from '../../i18n';

export interface PatCreateFormProps {
  submitting?: boolean;
  onSubmit: (payload: PersonalAccessTokenCreate) => Promise<void>;
}

interface PatFormValues {
  name: string;
  scopes: PatScope[];
  expires_in_days: number;
}

const EXPIRY_OPTIONS = localizedMeta(
  [7, 30, 90, 365].map((days) => ({
    value: days,
    label: `apiKeys.expiry.${days}`,
  })),
);

/** 创建 PAT：名称 + 最小权限 scope 多选 + 有效期。 */
export function PatCreateForm({ submitting = false, onSubmit }: PatCreateFormProps) {
  const [form] = Form.useForm<PatFormValues>();
  const scopeOptions = PAT_SCOPES.map((scope) => ({
    value: scope,
    label: `${t(`patScope.${scope}.label`)} · ${scope}`,
  }));

  const handleFinish = async (values: PatFormValues): Promise<void> => {
    try {
      await onSubmit({
        name: values.name.trim(),
        scopes: values.scopes,
        expires_in_days: values.expires_in_days,
      });
      form.resetFields();
    } catch {
      // API 层已 toast；保留输入
    }
  };

  return (
    <Form<PatFormValues>
      form={form}
      layout="vertical"
      initialValues={{ name: '', scopes: ['tasks:read', 'tasks:write'], expires_in_days: 30 }}
      onFinish={(values) => void handleFinish(values)}
      scrollToFirstError={{ block: 'center' }}
    >
      <Space size={16} align="start" wrap style={{ width: '100%' }}>
        <Form.Item
          name="name"
          label={t('apiKeys.name')}
          style={{ minWidth: 280 }}
          rules={[
            { required: true, message: t('apiKeys.nameRequired') },
            { min: 1, max: 64, message: t('apiKeys.nameLength') },
          ]}
        >
          <Input placeholder={t('apiKeys.namePlaceholder')} maxLength={64} autoComplete="off" />
        </Form.Item>
        <Form.Item
          name="expires_in_days"
          label={t('apiKeys.expiry')}
          rules={[{ required: true, message: t('apiKeys.expiryRequired') }]}
        >
          <Select options={EXPIRY_OPTIONS} style={{ width: 160 }} />
        </Form.Item>
      </Space>

      <Form.Item
        name="scopes"
        label={t('apiKeys.scopes')}
        rules={[
          {
            validator: async (_rule, value: PatScope[] | undefined) => {
              if (!Array.isArray(value) || value.length === 0) {
                throw new Error(t('apiKeys.scopesRequired'));
              }
            },
          },
        ]}
      >
        <Select mode="multiple" options={scopeOptions} optionFilterProp="label" />
      </Form.Item>

      <Button type="primary" htmlType="submit" loading={submitting}>
        {submitting ? t('apiKeys.creating') : t('apiKeys.create')}
      </Button>
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginTop: 12, marginBottom: 0 }}>
        {t('apiKeys.hashNotice')}
      </Typography.Paragraph>
    </Form>
  );
}