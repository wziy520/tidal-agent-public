import { useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Divider,
  Form,
  Input,
  Select,
  Space,
  Spin,
  Table,
  Typography,
  type TableColumnsType,
} from 'antd';
import { MCP_TOOL_LEVEL_META, TOOL_PIN_META } from '../../api/types';
import { useMcpCatalog, useMyConnectors } from '../../hooks/useMcp';
import { t } from '../../i18n';
import { notify } from '../../utils/notify';
import { ToolLevelTag, ToolPinnedBadge } from '../mcp/ToolBadges';
import { parseArgsJson } from './mcpToolCalls';
import type { WizardFormValues, WizardMcpToolFormValue } from './wizardTypes';

export interface StepMcpToolsProps {
  onBack: () => void;
  onNext: () => void;
}

type CallRow = WizardMcpToolFormValue & { rowKey: string };

/** 向导第 5 步：从「我的连接器」选择白名单工具、填 args，并声明 context_refs。 */
export function StepMcpTools({ onBack, onNext }: StepMcpToolsProps) {
  const form = Form.useFormInstance<WizardFormValues>();
  const myQuery = useMyConnectors();
  const catalogQuery = useMcpCatalog();
  const [addError, setAddError] = useState<string | null>(null);
  const [callVersion, setCallVersion] = useState(0);

  const configs = myQuery.data ?? [];
  const catalog = catalogQuery.data ?? [];
  // mcp_tools 不以 Form.Item 注册，直接读 store；用版本号驱动重渲染。
  const calls = useMemo(
    () => (form.getFieldValue('mcp_tools') as WizardMcpToolFormValue[] | undefined) ?? [],
    [form, callVersion],
  );
  const draftConnector = Form.useWatch('mcp_draft_connector', form) as string | undefined;
  const draftTool = Form.useWatch('mcp_draft_tool', form) as string | undefined;

  const config = configs.find((item) => item.connector_id === draftConnector);
  const connector = catalog.find((item) => item.id === draftConnector);
  const allowedTools =
    config && connector
      ? connector.tools.filter((tool) => config.allowed_tools.includes(tool.name))
      : [];
  const selectedTool = connector?.tools.find((tool) => tool.name === draftTool);

  const connectorOptions = configs.map((item) => {
    const meta = catalog.find((candidate) => candidate.id === item.connector_id);
    return {
      value: item.connector_id,
      label: meta
        ? t('wizard.mcpToolCount', { name: meta.name, n: item.allowed_tools.length })
        : item.connector_id,
    };
  });

  const handleAdd = async (): Promise<void> => {
    setAddError(null);
    try {
      await form.validateFields(['mcp_draft_connector', 'mcp_draft_tool', 'mcp_draft_args']);
    } catch {
      return;
    }
    const connectorId = form.getFieldValue('mcp_draft_connector') as string;
    const tool = form.getFieldValue('mcp_draft_tool') as string;
    const rawArgs = form.getFieldValue('mcp_draft_args') as string | undefined;
    const parsed = parseArgsJson(rawArgs);
    if (!parsed.ok) {
      setAddError(t('wizard.mcpArgsInvalid'));
      return;
    }
    const next: WizardMcpToolFormValue[] = [
      ...calls,
      { connector_id: connectorId, tool, args_json: (rawArgs ?? '').trim() || '{}' },
    ];
    form.setFieldValue('mcp_tools', next);
    form.setFieldsValue({ mcp_draft_tool: undefined, mcp_draft_args: '{}' });
    setCallVersion((version) => version + 1);
    notify.success(t('wizard.mcpAdded'));
  };

  const handleRemove = (index: number): void => {
    form.setFieldValue(
      'mcp_tools',
      calls.filter((_call, position) => position !== index),
    );
    setCallVersion((version) => version + 1);
  };

  const rows: CallRow[] = calls.map((call, index) => ({
    ...call,
    rowKey: `${call.connector_id}-${call.tool}-${index}`,
  }));

  const columns: TableColumnsType<CallRow> = [
    {
      title: t('wizard.mcpConnector'),
      dataIndex: 'connector_id',
      key: 'connector_id',
      width: 240,
      render: (connectorId: string) =>
        catalog.find((item) => item.id === connectorId)?.name ?? connectorId,
    },
    {
      title: t('wizard.mcpTool'),
      dataIndex: 'tool',
      key: 'tool',
      width: 200,
      render: (tool: string) => <Typography.Text code>{tool}</Typography.Text>,
    },
    {
      title: t('wizard.mcpArgs'),
      dataIndex: 'args_json',
      key: 'args_json',
      render: (args: string) => (
        <Typography.Text code style={{ fontSize: 12 }}>
          {args}
        </Typography.Text>
      ),
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 90,
      render: (_value, _row, index) => (
        <Button size="small" danger onClick={() => handleRemove(index)}>
          {t('wizard.mcpRemove')}
        </Button>
      ),
    },
  ];

  return (
    <div>
      <Typography.Paragraph type="secondary">{t('wizard.mcpHint')}</Typography.Paragraph>

      {myQuery.isLoading ? (
        <Space style={{ marginBottom: 16 }}>
          <Spin size="small" />
          <Typography.Text type="secondary">{t('common.loading')}</Typography.Text>
        </Space>
      ) : null}

      {myQuery.isError ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message={t('wizard.mcpLoadFailed')}
          action={
            <Button size="small" onClick={() => void myQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}

      {!myQuery.isLoading && !myQuery.isError && configs.length === 0 ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message={t('wizard.mcpEmpty')}
          description={t('wizard.mcpEmptyDescription')}
          action={<Typography.Link href="/mcp">{t('wizard.mcpGoConfigure')}</Typography.Link>}
        />
      ) : null}

      {configs.length > 0 ? (
        <>
          <Space size={12} align="start" wrap style={{ width: '100%' }}>
            <Form.Item
              name="mcp_draft_connector"
              label={t('wizard.mcpConnector')}
              style={{ minWidth: 280 }}
              rules={[{ required: true, message: t('wizard.mcpConnectorRequired') }]}
            >
              <Select
                options={connectorOptions}
                placeholder={t('wizard.mcpConnector')}
                onChange={() => form.setFieldValue('mcp_draft_tool', undefined)}
              />
            </Form.Item>
            <Form.Item
              name="mcp_draft_tool"
              label={t('wizard.mcpTool')}
              style={{ minWidth: 260 }}
              rules={[{ required: true, message: t('wizard.mcpToolRequired') }]}
            >
              <Select
                disabled={!config}
                placeholder={t('wizard.mcpTool')}
                options={allowedTools.map((tool) => ({
                  value: tool.name,
                  label: `${tool.name} · ${MCP_TOOL_LEVEL_META[tool.level].label}`,
                }))}
              />
            </Form.Item>
          </Space>

          {selectedTool ? (
            <Space size={6} wrap style={{ marginBottom: 12 }}>
              <ToolLevelTag level={selectedTool.level} />
              <ToolPinnedBadge status={selectedTool.pinned_status} />
              {selectedTool.pinned_status !== 'ACTIVE' ? (
                <Typography.Text type="warning" style={{ fontSize: 12 }}>
                  {TOOL_PIN_META[selectedTool.pinned_status].hint}
                </Typography.Text>
              ) : null}
            </Space>
          ) : null}

          <Form.Item
            name="mcp_draft_args"
            label={t('wizard.mcpArgs')}
            extra={t('wizard.mcpArgsHint')}
            rules={[
              {
                validator: async (_rule, value: string | undefined) => {
                  if (!parseArgsJson(value).ok) throw new Error(t('wizard.mcpArgsInvalid'));
                },
              },
            ]}
          >
            <Input.TextArea rows={3} spellCheck={false} style={{ fontFamily: 'monospace' }} />
          </Form.Item>

          <Button onClick={() => void handleAdd()}>{t('wizard.mcpAdd')}</Button>
          {addError ? (
            <Alert type="error" showIcon style={{ marginTop: 12 }} message={addError} />
          ) : null}

          <Divider />
          <Typography.Title level={5}>{t('wizard.mcpCalls')}</Typography.Title>
          {rows.length === 0 ? (
            <Alert type="info" showIcon message={t('wizard.mcpNoCalls')} />
          ) : (
            <Table<CallRow>
              rowKey="rowKey"
              size="small"
              columns={columns}
              dataSource={rows}
              pagination={false}
            />
          )}
        </>
      ) : null}

      <Divider />
      <Form.Item
        name="context_refs"
        label={t('wizard.contextRefs')}
        extra={t('wizard.contextRefsHint')}
      >
        <Select
          mode="tags"
          tokenSeparators={[',', ' ']}
          placeholder={t('wizard.contextRefsPlaceholder')}
        />
      </Form.Item>

      <Space>
        <Button onClick={onBack}>{t('common.previous')}</Button>
        <Button type="primary" onClick={onNext}>
          {t('common.next')}
        </Button>
      </Space>
    </div>
  );
}