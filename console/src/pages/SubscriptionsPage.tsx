import { useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
} from 'antd';
import { PlusOutlined, ReloadOutlined } from '@ant-design/icons';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import * as subscriptionsApi from '../api/subscriptions';
import type {
  Subscription,
  SubscriptionPreset,
} from '../api/subscriptions';
import { PageHeader } from '../components/common/PageHeader';
import { EmptyState } from '../components/common/EmptyState';
import { PageSkeleton } from '../components/common/PageSkeleton';
import { dayjs, t } from '../i18n';
import { notify } from '../utils/notify';

interface FormValues {
  preset?: string;
  workflow_id: string;
  cron: string;
  timezone: string;
  title: string;
  task_type?: string;
  params: string;
  enabled: boolean;
}

function paramsText(value: Record<string, unknown>): string {
  return JSON.stringify(value ?? {}, null, 2);
}

function parseParams(value: string): Record<string, unknown> {
  if (!value.trim()) return {};
  const parsed: unknown = JSON.parse(value);
  if (parsed === null || Array.isArray(parsed) || typeof parsed !== 'object') {
    throw new Error(t('subscriptions.paramsInvalid'));
  }
  return parsed as Record<string, unknown>;
}

export default function SubscriptionsPage() {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<Subscription | null>(null);
  const [open, setOpen] = useState(false);
  const [form] = Form.useForm<FormValues>();

  const listQuery = useQuery({
    queryKey: ['subscriptions'],
    queryFn: subscriptionsApi.list,
  });
  const presetQuery = useQuery({
    queryKey: ['subscriptions', 'presets'],
    queryFn: subscriptionsApi.presets,
  });

  const presets = presetQuery.data ?? [];
  const presetIndex = useMemo(() => {
    const index = new Map<string, SubscriptionPreset>();
    presets.forEach((preset) => index.set(preset.story_id, preset));
    return index;
  }, [presets]);

  const refresh = (): void => {
    void queryClient.invalidateQueries({ queryKey: ['subscriptions'] });
  };

  const saveMutation = useMutation({
    mutationFn: async (values: FormValues) => {
      const params = parseParams(values.params);
      const payload = {
        workflow_id: values.workflow_id.trim(),
        cron: values.cron.trim() || null,
        timezone: values.timezone.trim() || null,
        title: values.title.trim() || null,
        task_type: values.task_type || null,
        params,
        enabled: values.enabled,
      };
      if (editing) return subscriptionsApi.update(editing.id, payload);
      return subscriptionsApi.create(payload);
    },
    onSuccess: () => {
      notify.success(t('subscriptions.saved'));
      setOpen(false);
      setEditing(null);
      refresh();
    },
  });

  const deleteMutation = useMutation({
    mutationFn: subscriptionsApi.remove,
    onSuccess: () => {
      notify.success(t('subscriptions.deleted'));
      refresh();
    },
  });

  const triggerMutation = useMutation({
    mutationFn: subscriptionsApi.trigger,
    onSuccess: (result) => {
      notify.success(t('subscriptions.triggered', { taskId: result.task_id }));
      refresh();
    },
  });

  const openCreate = (): void => {
    setEditing(null);
    form.setFieldsValue({
      workflow_id: '',
      cron: '',
      timezone: 'Asia/Shanghai',
      title: '',
      params: '{}',
      enabled: true,
    });
    setOpen(true);
  };

  const openEdit = (record: Subscription): void => {
    setEditing(record);
    form.setFieldsValue({
      workflow_id: record.workflow_id,
      cron: record.cron,
      timezone: record.timezone,
      title: record.title ?? '',
      task_type: record.task_type,
      params: paramsText(record.params),
      enabled: record.enabled,
    });
    setOpen(true);
  };

  const applyPreset = (storyId: string): void => {
    const preset = presetIndex.get(storyId);
    if (!preset) return;
    form.setFieldsValue({
      workflow_id: preset.workflow_id,
      cron: preset.cron,
      timezone: preset.timezone,
      title: preset.title,
      task_type: preset.task_type,
      params: paramsText(preset.default_params),
      enabled: true,
    });
  };

  const submit = async (): Promise<void> => {
    try {
      const values = await form.validateFields();
      await saveMutation.mutateAsync(values);
    } catch (error) {
      if (error instanceof Error && error.message === t('subscriptions.paramsInvalid')) {
        notify.error(error.message);
      }
      // antd form errors are rendered inline.
    }
  };

  if (listQuery.isLoading) return <PageSkeleton />;

  const columns = [
    {
      title: t('subscriptions.workflowId'),
      dataIndex: 'workflow_id',
      key: 'workflow_id',
      render: (value: string, record: Subscription) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>{record.title || value}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {value} · {record.task_type}
          </Typography.Text>
        </Space>
      ),
    },
    { title: t('subscriptions.cron'), dataIndex: 'cron', key: 'cron' },
    {
      title: t('subscriptions.nextRun'),
      dataIndex: 'next_run_at',
      key: 'next_run_at',
      render: (value: string | null) =>
        value ? dayjs(value).format('YYYY-MM-DD HH:mm') : t('subscriptions.never'),
    },
    {
      title: t('subscriptions.lastRun'),
      dataIndex: 'last_run_at',
      key: 'last_run_at',
      render: (value: string | null) =>
        value ? dayjs(value).format('YYYY-MM-DD HH:mm') : t('subscriptions.never'),
    },
    {
      title: t('subscriptions.runs'),
      key: 'runs',
      render: (_: unknown, record: Subscription) => (
        <Space size={4}>
          <Tag color="blue">{record.run_count}</Tag>
          {record.failure_count > 0 ? (
            <Tag color="red">{record.failure_count}</Tag>
          ) : null}
        </Space>
      ),
    },
    {
      title: t('subscriptions.enabled'),
      dataIndex: 'enabled',
      key: 'enabled',
      render: (value: boolean) => (
        <Tag color={value ? 'green' : 'default'}>
          {value ? 'on' : 'off'}
        </Tag>
      ),
    },
    {
      title: t('subscriptions.actions'),
      key: 'actions',
      render: (_: unknown, record: Subscription) => (
        <Space wrap size={4}>
          <Button
            size="small"
            type="link"
            loading={triggerMutation.isPending}
            onClick={() => triggerMutation.mutate(record.id)}
          >
            {t('subscriptions.trigger')}
          </Button>
          <Button size="small" type="link" onClick={() => openEdit(record)}>
            {t('subscriptions.edit')}
          </Button>
          <Popconfirm
            title={t('subscriptions.deleteConfirm')}
            onConfirm={() => deleteMutation.mutate(record.id)}
          >
            <Button size="small" type="link" danger>
              {t('subscriptions.delete')}
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <div>
      <PageHeader
        title={t('subscriptions.title')}
        subtitle={t('subscriptions.subtitle')}
        actions={
          <Space>
            <Button icon={<ReloadOutlined />} onClick={refresh}>
              {t('common.refresh')}
            </Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>
              {t('subscriptions.create')}
            </Button>
          </Space>
        }
      />
      {listQuery.isError ? (
        <Alert type="error" showIcon message={t('subscriptions.loadError')} />
      ) : null}

      <Card size="small" className="subscriptions-card" data-testid="subscriptions-table">
        {(listQuery.data ?? []).length === 0 && !listQuery.isError ? (
          <EmptyState
            title={t('subscriptions.empty')}
            action={
              <Button type="primary" onClick={openCreate}>
                {t('subscriptions.create')}
              </Button>
            }
          />
        ) : (
          <Table
            rowKey="id"
            size="small"
            dataSource={listQuery.data ?? []}
            columns={columns}
            pagination={false}
          />
        )}
      </Card>

      <Modal
        title={editing ? t('subscriptions.edit') : t('subscriptions.create')}
        open={open}
        onCancel={() => {
          setOpen(false);
          setEditing(null);
        }}
        onOk={() => void submit()}
        okText={t('subscriptions.save')}
        cancelText={t('subscriptions.cancel')}
        confirmLoading={saveMutation.isPending}
        destroyOnClose
        width={640}
      >
        <Form form={form} layout="vertical" preserve={false}>
          <Form.Item label={t('subscriptions.preset')} name="preset">
            <Select
              allowClear
              placeholder={t('subscriptions.presetPlaceholder')}
              options={presets.map((preset) => ({
                value: preset.story_id,
                label: `${preset.story_id} · ${preset.title} (${preset.cadence})`,
              }))}
              onChange={(value?: string) => {
                if (value) applyPreset(value);
              }}
            />
          </Form.Item>
          <Form.Item
            label={t('subscriptions.workflowId')}
            name="workflow_id"
            extra={t('subscriptions.workflowIdHint')}
            rules={[{ required: true, message: t('subscriptions.workflowId') }]}
          >
            <Input />
          </Form.Item>
          <Space size={12} style={{ width: '100%' }} align="start">
            <Form.Item
              label={t('subscriptions.cron')}
              name="cron"
              extra={t('subscriptions.cronHint')}
              rules={[{ required: true, message: t('subscriptions.cronRequired') }]}
              style={{ flex: 1 }}
            >
              <Input placeholder="0 22 * * 0" />
            </Form.Item>
            <Form.Item label={t('subscriptions.timezone')} name="timezone">
              <Input placeholder="Asia/Shanghai" />
            </Form.Item>
          </Space>
          <Form.Item label={t('subscriptions.taskType')} name="task_type">
            <Input disabled={Boolean(editing)} />
          </Form.Item>
          <Form.Item label={t('subscriptions.title')} name="title">
            <Input />
          </Form.Item>
          <Form.Item label={t('subscriptions.params')} name="params">
            <Input.TextArea rows={6} spellCheck={false} />
          </Form.Item>
          <Form.Item label={t('subscriptions.enabled')} name="enabled" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}