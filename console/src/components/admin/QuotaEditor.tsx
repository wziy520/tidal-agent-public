import { useEffect } from 'react';
import { Form, InputNumber, Modal } from 'antd';
import type { Tenant, TenantQuota } from '../../api/types';
import { t } from '../../i18n';

export interface QuotaEditorProps {
  tenant: Tenant | null;
  open: boolean;
  submitting?: boolean;
  onCancel: () => void;
  onSubmit: (quota: TenantQuota) => Promise<void>;
}

export function QuotaEditor({
  tenant,
  open,
  submitting = false,
  onCancel,
  onSubmit,
}: QuotaEditorProps) {
  const [form] = Form.useForm<TenantQuota>();

  useEffect(() => {
    if (open && tenant) form.setFieldsValue({ ...tenant.quota });
  }, [open, tenant, form]);

  const fields: { name: keyof TenantQuota; label: string; step?: number }[] = [
    { name: 'max_concurrent', label: t('admin.quota.maxConcurrent') },
    { name: 'daily_cpu_hours', label: t('admin.quota.dailyCpuHours') },
    { name: 'daily_tokens', label: t('admin.quota.dailyTokens') },
    { name: 'weight', label: t('admin.quota.weight'), step: 0.1 },
  ];

  return (
    <Modal
      open={open}
      title={t('admin.quota.title', { name: tenant?.display_name ?? '' })}
      okText={t('common.save')}
      cancelText={t('common.cancel')}
      confirmLoading={submitting}
      onCancel={onCancel}
      onOk={() => form.submit()}
      destroyOnHidden={false}
    >
      <Form<TenantQuota>
        form={form}
        layout="vertical"
        onFinish={(values) => {
          void onSubmit(values);
        }}
      >
        {fields.map((field) => (
          <Form.Item
            key={field.name}
            name={field.name}
            label={field.label}
            rules={[
              { required: true, message: t('form.required') },
              {
                validator: async (_rule, value: unknown) => {
                  if (typeof value !== 'number' || value <= 0) throw new Error(t('admin.quota.positive'));
                },
              },
            ]}
          >
            <InputNumber min={0} step={field.step ?? 1} style={{ width: '100%' }} />
          </Form.Item>
        ))}
      </Form>
    </Modal>
  );
}