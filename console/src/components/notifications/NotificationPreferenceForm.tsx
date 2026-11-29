import { Button, Checkbox, Form, Input, Space, Typography } from 'antd';
import {
  NOTIFICATION_CHANNELS,
  NOTIFICATION_CHANNEL_META,
  NOTIFICATION_EVENTS,
  type NotificationChannel,
  type NotificationPreference,
  type NotificationPreferenceUpdate,
} from '../../api/types';
import { t } from '../../i18n';

export interface NotificationPreferenceFormProps {
  preference: NotificationPreference;
  saving?: boolean;
  onSave: (payload: NotificationPreferenceUpdate) => Promise<void> | void;
}

interface NotificationFormValues {
  channels: NotificationChannel[];
  events: string[];
  im_webhook?: string;
  email?: string;
}

function trimmedOrNull(value: string | undefined): string | null {
  const next = value?.trim();
  return next ? next : null;
}

function httpUrlValidator(_rule: unknown, value: string | undefined): Promise<void> {
  if (!value) return Promise.resolve();
  try {
    const url = new URL(value);
    if (url.protocol === 'http:' || url.protocol === 'https:') return Promise.resolve();
  } catch {
    // 落到统一错误
  }
  return Promise.reject(new Error(t('notifications.imWebhookInvalid')));
}

export function NotificationPreferenceForm({
  preference,
  saving = false,
  onSave,
}: NotificationPreferenceFormProps) {
  const [form] = Form.useForm<NotificationFormValues>();

  const handleFinish = async (values: NotificationFormValues): Promise<void> => {
    await onSave({
      channels: values.channels ?? [],
      events: values.events ?? [],
      im_webhook: trimmedOrNull(values.im_webhook),
      email: trimmedOrNull(values.email),
    });
  };

  return (
    <Form<NotificationFormValues>
      form={form}
      layout="vertical"
      initialValues={{
        channels: preference.channels,
        events: preference.events,
        im_webhook: preference.im_webhook ?? '',
        email: preference.email ?? '',
      }}
      onFinish={(values) => void handleFinish(values)}
      scrollToFirstError={{ block: 'center' }}
    >
      <Form.Item
        name="channels"
        label={t('notifications.channels')}
        rules={[
          {
            required: true,
            type: 'array',
            min: 1,
            message: t('notifications.channelsRequired'),
          },
        ]}
      >
        <Checkbox.Group
          options={NOTIFICATION_CHANNELS.map((channel) => ({
            value: channel,
            label: NOTIFICATION_CHANNEL_META[channel].label,
          }))}
        />
      </Form.Item>

      <Form.Item name="events" label={t('notifications.events')} extra={t('notifications.hint')}>
        <Checkbox.Group
          options={NOTIFICATION_EVENTS.map((event) => ({
            value: event.value,
            label: event.label,
          }))}
        />
      </Form.Item>

      <Space size={16} align="start" wrap style={{ width: '100%' }}>
        <Form.Item
          name="im_webhook"
          label={t('notifications.imWebhook')}
          style={{ minWidth: 320 }}
          rules={[{ validator: httpUrlValidator }]}
        >
          <Input placeholder={t('notifications.imWebhookPlaceholder')} allowClear />
        </Form.Item>
        <Form.Item
          name="email"
          label={t('notifications.email')}
          style={{ minWidth: 260 }}
          rules={[{ type: 'email', message: t('notifications.emailInvalid') }]}
        >
          <Input placeholder={t('notifications.emailPlaceholder')} allowClear />
        </Form.Item>
      </Space>

      <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
        {t('notifications.hint')}
      </Typography.Paragraph>

      <Button type="primary" htmlType="submit" loading={saving}>
        {saving ? t('notifications.saving') : t('notifications.save')}
      </Button>
    </Form>
  );
}