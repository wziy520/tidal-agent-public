import { useState } from 'react';
import { Alert, Button, Modal, Space, Table, Tag, Typography, type TableColumnsType } from 'antd';
import {
  MCP_CATEGORY_META,
  type CatalogConnector,
  type Credential,
  type McpToolInfo,
  type UserConnectorConfig,
} from '../../api/types';
import { useConnectorTools } from '../../hooks/useMcp';
import { t } from '../../i18n';
import { formatDateTime } from '../../utils/datetime';
import { ConfirmButton } from '../common/ConfirmButton';
import { EmptyState } from '../common/EmptyState';
import { MetaTag, PresetMetaTag } from '../common/MetaTag';
import { RelativeTime } from '../common/RelativeTime';
import { TableSkeleton } from '../common/TableSkeleton';
import { ToolLevelTag, ToolPinnedBadge } from './ToolBadges';

export interface MyConnectorListProps {
  configs: UserConnectorConfig[];
  catalog: CatalogConnector[];
  credentials: Credential[];
  loading?: boolean;
  onEdit: (config: UserConnectorConfig) => void;
  onDelete: (config: UserConnectorConfig) => void | Promise<void>;
}

interface DiscoveryTarget {
  config: UserConnectorConfig;
  connector: CatalogConnector | null;
}

function ToolDiscoveryModal({
  target,
  onClose,
}: {
  target: DiscoveryTarget | null;
  onClose: () => void;
}) {
  const query = useConnectorTools(target?.config.id ?? null);
  const columns: TableColumnsType<McpToolInfo> = [
    {
      title: 'Tool',
      dataIndex: 'name',
      key: 'name',
      render: (name: string, tool) => (
        <Space direction="vertical" size={2}>
          <Typography.Text strong>{name}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {tool.description}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: 'Level',
      dataIndex: 'level',
      key: 'level',
      width: 100,
      render: (level: McpToolInfo['level']) => <ToolLevelTag level={level} />,
    },
    {
      title: t('mcp.uidLabel'),
      dataIndex: 'tool_uid',
      key: 'tool_uid',
      width: 210,
      render: (uid: string, tool) => (
        <Space direction="vertical" size={2}>
          <Typography.Text code style={{ fontSize: 11 }} copyable={{ text: uid }}>
            {uid.slice(0, 16)}…
          </Typography.Text>
          <ToolPinnedBadge status={tool.pinned_status} />
        </Space>
      ),
    },
  ];

  return (
    <Modal
      open={target !== null}
      title={t('mcp.discoveryTitle', { name: target?.connector?.name ?? '' })}
      footer={<Button onClick={onClose}>{t('common.close')}</Button>}
      onCancel={onClose}
      width={760}
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message={t('mcp.discoveryHint')}
      />
      {query.isLoading ? (
        <TableSkeleton rows={3} label={t('mcp.discoveryLoading')} />
      ) : null}
      {query.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('mcp.discoveryFailed')}
          action={
            <Button size="small" onClick={() => void query.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}
      {query.data ? (
        <>
          <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
            {t('mcp.discoveredAt', { time: formatDateTime(query.data.discovered_at) })}
          </Typography.Paragraph>
          <Table<McpToolInfo>
            rowKey="name"
            size="small"
            columns={columns}
            dataSource={query.data.tools}
            pagination={false}
            locale={{ emptyText: t('mcp.discoveryEmpty') }}
          />
        </>
      ) : null}
    </Modal>
  );
}

/** 「我的连接器」列表：编辑 / 删除 / 工具发现（tool_uid 钉住状态）。 */
export function MyConnectorList({
  configs,
  catalog,
  credentials,
  loading = false,
  onEdit,
  onDelete,
}: MyConnectorListProps) {
  const [target, setTarget] = useState<DiscoveryTarget | null>(null);

  const connectorOf = (config: UserConnectorConfig): CatalogConnector | null =>
    catalog.find((connector) => connector.id === config.connector_id) ?? null;

  const credentialLabel = (config: UserConnectorConfig): string => {
    const credential = credentials.find((item) => item.id === config.credential_id);
    return credential ? credential.host : (config.credential_id ?? '—');
  };

  const columns: TableColumnsType<UserConnectorConfig> = [
    {
      title: t('mcp.columnName'),
      key: 'connector',
      width: 280,
      render: (_value, config) => {
        const connector = connectorOf(config);
        return (
          <Space direction="vertical" size={2}>
            <Space size={6}>
              <Tag>{config.connector_id}</Tag>
              <Typography.Text strong>{connector?.name ?? t('mcp.unknownConnector')}</Typography.Text>
            </Space>
            {connector ? (
              <PresetMetaTag color={MCP_CATEGORY_META[connector.category].color}>
                {MCP_CATEGORY_META[connector.category].label}
              </PresetMetaTag>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: t('mcp.columnCredential'),
      key: 'credential',
      width: 160,
      render: (_value, config) => <Typography.Text>{credentialLabel(config)}</Typography.Text>,
    },
    {
      title: t('mcp.columnAllowedTools'),
      key: 'allowed_tools',
      render: (_value, config) => (
        <Space size={4} wrap>
          {config.allowed_tools.slice(0, 3).map((tool) => (
            <MetaTag key={tool} tone="info">
              {tool}
            </MetaTag>
          ))}
          {config.allowed_tools.length > 3 ? (
            <MetaTag>+{config.allowed_tools.length - 3}</MetaTag>
          ) : null}
        </Space>
      ),
    },
    {
      title: t('mcp.columnCreated'),
      dataIndex: 'created_at',
      key: 'created_at',
      width: 130,
      render: (value: string) => <RelativeTime value={value} />,
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 240,
      render: (_value, config) => (
        <Space size={6}>
          <Button
            size="small"
            onClick={() => setTarget({ config, connector: connectorOf(config) })}
          >
            {t('mcp.discover')}
          </Button>
          <Button size="small" onClick={() => onEdit(config)}>
            {t('common.edit')}
          </Button>
          <ConfirmButton
            title={t('mcp.deleteTitle')}
            description={t('mcp.deleteDescription')}
            danger
            onConfirm={() => onDelete(config)}
          >
            {t('mcp.delete')}
          </ConfirmButton>
        </Space>
      ),
    },
  ];

  if (loading && configs.length === 0) {
    return <TableSkeleton rows={3} label={t('mcp.loadingMine')} />;
  }

  return (
    <>
      <Table<UserConnectorConfig>
        rowKey="id"
        size="small"
        columns={columns}
        dataSource={configs}
        loading={loading}
        pagination={false}
        scroll={{ x: 900 }}
        locale={{
          emptyText: (
            <EmptyState title={t('mcp.myEmpty')} description={t('mcp.myEmptyDescription')} />
          ),
        }}
      />
      <ToolDiscoveryModal target={target} onClose={() => setTarget(null)} />
    </>
  );
}