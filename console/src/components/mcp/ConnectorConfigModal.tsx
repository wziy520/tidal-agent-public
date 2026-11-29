import { useEffect } from 'react';
import { Alert, Checkbox, Form, Input, Modal, Select, Space, Tag, Typography } from 'antd';
import { Link } from 'react-router-dom';
import type {
  CatalogConnector,
  Credential,
  UserConnectorConfig,
  UserConnectorConfigCreate,
} from '../../api/types';
import { t } from '../../i18n';
import { ToolLevelTag, ToolPinnedBadge } from './ToolBadges';

export interface ConnectorConfigModalProps {
  open: boolean;
  connector: CatalogConnector | null;
  config?: UserConnectorConfig | null;
  credentials: Credential[];
  credentialsLoading?: boolean;
  submitting: boolean;
  onCancel: () => void;
  onSubmit: (payload: UserConnectorConfigCreate) => Promise<void>;
}

interface ConfigFormValues {
  credential_id: string;
  allowed_tools: string[];
  defaults_json: string;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseDefaults(raw: string | undefined): Record<string, unknown> | null {
  const text = (raw ?? '').trim();
  if (!text) return {};
  try {
    const parsed: unknown = JSON.parse(text);
    return isObject(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

/** 启用/编辑「我的连接器」：绑定本人 vault 凭据 + 工具白名单 + 默认参数。 */
export function ConnectorConfigModal({
  open,
  connector,
  config,
  credentials,
  credentialsLoading = false,
  submitting,
  onCancel,
  onSubmit,
}: ConnectorConfigModalProps) {
  const [form] = Form.useForm<ConfigFormValues>();
  const editing = Boolean(config);

  useEffect(() => {
    if (!open || !connector) return;
    const defaultTools = config
      ? config.allowed_tools
      : connector.tools.filter((tool) => tool.level === 'L1').map((tool) => tool.name);
    form.setFieldsValue({
      credential_id: config?.credential_id ?? undefined,
      allowed_tools: defaultTools,
      defaults_json: JSON.stringify(config?.defaults ?? {}, null, 2),
    });
  }, [open, connector, config, form]);

  useEffect(() => {
    if (!open) return;
    if (!form.getFieldValue('credential_id') && credentials[0]) {
      form.setFieldValue('credential_id', credentials[0].id);
    }
  }, [open, credentials, form]);

  const handleFinish = async (values: ConfigFormValues): Promise<void> => {
    if (!connector) return;
    const defaults = parseDefaults(values.defaults_json);
    if (defaults === null) return;
    try {
      await onSubmit({
        connector_id: connector.id,
        credential_id: values.credential_id,
        allowed_tools: values.allowed_tools,
        defaults,
      });
    } catch {
      // API 层已 toast；保持弹窗打开便于修正
    }
  };

  return (
    <Modal
      open={open}
      title={
        connector
          ? editing
            ? t('mcp.editTitle', { name: connector.name })
            : t('mcp.configureTitle', { name: connector.name })
          : ''
      }
      width={720}
      okText={submitting ? t('mcp.saving') : t('mcp.save')}
      cancelText={t('common.cancel')}
      confirmLoading={submitting}
      onOk={() => form.submit()}
      onCancel={onCancel}
      maskClosable={false}
    >
      <Form<ConfigFormValues>
        form={form}
        layout="vertical"
        onFinish={(values) => void handleFinish(values)}
        scrollToFirstError={{ block: 'center' }}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message={t('mcp.credentialHint')}
        />
        <Form.Item label={t('mcp.columnRoles')} style={{ marginBottom: 12 }}>
          <Space size={4} wrap>
            {connector?.mapped_roles.map((role) => (
              <Tag key={role}>{role}</Tag>
            ))}
          </Space>
        </Form.Item>

        <Form.Item
          name="credential_id"
          label={t('mcp.credential')}
          rules={[{ required: true, message: t('mcp.credentialRequired') }]}
        >
          <Select
            loading={credentialsLoading}
            placeholder={t('mcp.credentialPlaceholder')}
            options={credentials.map((credential) => ({
              value: credential.id,
              label: `${credential.host} · ${credential.id}`,
            }))}
            notFoundContent={
              <Typography.Text type="secondary">{t('mcp.noCredential')}</Typography.Text>
            }
          />
        </Form.Item>
        {credentials.length === 0 && !credentialsLoading ? (
          <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 16 }}
            message={t('mcp.noCredential')}
            action={<Link to="/credentials">{t('mcp.goRegisterCredential')}</Link>}
          />
        ) : null}

        <Form.Item
          name="allowed_tools"
          label={t('mcp.allowedTools')}
          extra={t('mcp.allowedToolsHint')}
          rules={[
            {
              validator: async (_rule, value: string[] | undefined) => {
                if (!Array.isArray(value) || value.length === 0) {
                  throw new Error(t('mcp.allowedToolsRequired'));
                }
              },
            },
          ]}
        >
          <Checkbox.Group style={{ width: '100%' }}>
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              {connector?.tools.map((tool) => (
                <Checkbox key={tool.name} value={tool.name}>
                  <Space size={6} wrap>
                    <Typography.Text code>{tool.name}</Typography.Text>
                    <ToolLevelTag level={tool.level} />
                    <ToolPinnedBadge status={tool.pinned_status} />
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {tool.description}
                    </Typography.Text>
                  </Space>
                </Checkbox>
              ))}
            </Space>
          </Checkbox.Group>
        </Form.Item>

        <Form.Item
          name="defaults_json"
          label={t('mcp.defaults')}
          extra={t('mcp.defaultsHint')}
          rules={[
            {
              validator: async (_rule, value: string | undefined) => {
                if (parseDefaults(value) === null) throw new Error(t('mcp.defaultsInvalid'));
              },
            },
          ]}
        >
          <Input.TextArea rows={4} spellCheck={false} style={{ fontFamily: 'monospace' }} />
        </Form.Item>
      </Form>
    </Modal>
  );
}