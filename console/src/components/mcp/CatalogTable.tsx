import { Button, Space, Table, Tag, Tooltip, Typography, type TableColumnsType } from 'antd';
import {
  MCP_AUTH_META,
  MCP_CATEGORY_META,
  MCP_SENSITIVITY_META,
  type CatalogConnector,
  type McpToolInfo,
} from '../../api/types';
import { t } from '../../i18n';
import { EmptyState } from '../common/EmptyState';
import { PresetMetaTag } from '../common/MetaTag';
import { TableSkeleton } from '../common/TableSkeleton';
import { ToolBadges } from './ToolBadges';

export interface CatalogTableProps {
  connectors: CatalogConnector[];
  configuredIds: ReadonlySet<string>;
  loading?: boolean;
  onEnable: (connector: CatalogConnector) => void;
}

function ToolList({ tools }: { tools: McpToolInfo[] }) {
  return (
    <Space direction="vertical" size={6} style={{ width: '100%' }}>
      {tools.map((tool) => (
        <div key={tool.name}>
          <ToolBadges tool={tool} />
          <Typography.Paragraph type="secondary" style={{ margin: 0, fontSize: 12 }}>
            {tool.description} · {t('mcp.uidLabel')}: {tool.tool_uid.slice(0, 16)}…
          </Typography.Paragraph>
        </div>
      ))}
    </Space>
  );
}

/**
 * 连接器目录表格（P2-11）：
 * 列优先级为 名称/类别/认证/敏感级，协议与角色在窄屏收起；
 * 工具数移入展开区，primary 只保留给首个可启用项，降低行内噪声。
 */
export function CatalogTable({
  connectors,
  configuredIds,
  loading = false,
  onEnable,
}: CatalogTableProps) {
  const firstEnableId = connectors.find((connector) => !configuredIds.has(connector.id))?.id;

  const columns: TableColumnsType<CatalogConnector> = [
    {
      title: t('mcp.columnName'),
      dataIndex: 'name',
      key: 'name',
      width: 320,
      render: (name: string, connector) => (
        <Space direction="vertical" size={2}>
          <Space size={6} wrap>
            <Tag>{connector.id}</Tag>
            <Typography.Text strong>{name}</Typography.Text>
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {connector.description}
          </Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {t('mcp.toolCount', { n: connector.tools.length })}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: t('mcp.columnCategory'),
      dataIndex: 'category',
      key: 'category',
      width: 120,
      render: (category: CatalogConnector['category']) => (
        <PresetMetaTag color={MCP_CATEGORY_META[category].color}>
          {MCP_CATEGORY_META[category].label}
        </PresetMetaTag>
      ),
    },
    {
      title: t('mcp.columnAuth'),
      dataIndex: 'auth_model',
      key: 'auth_model',
      width: 130,
      render: (auth: CatalogConnector['auth_model']) => (
        <Tooltip title={MCP_AUTH_META[auth].hint}>
          <span>
            <PresetMetaTag color="geekblue">{MCP_AUTH_META[auth].label}</PresetMetaTag>
          </span>
        </Tooltip>
      ),
    },
    {
      title: t('mcp.columnSensitivity'),
      dataIndex: 'sensitivity',
      key: 'sensitivity',
      width: 100,
      render: (sensitivity: CatalogConnector['sensitivity']) => (
        <PresetMetaTag color={MCP_SENSITIVITY_META[sensitivity].color}>
          {MCP_SENSITIVITY_META[sensitivity].label}
        </PresetMetaTag>
      ),
    },
    {
      title: t('mcp.columnRoles'),
      dataIndex: 'mapped_roles',
      key: 'mapped_roles',
      width: 190,
      responsive: ['lg'],
      render: (roles: string[]) => (
        <Typography.Text style={{ fontSize: 12 }} ellipsis={{ tooltip: roles.join(' · ') }}>
          {roles.join(' · ')}
        </Typography.Text>
      ),
    },
    {
      title: t('mcp.columnProtocol'),
      dataIndex: 'protocol',
      key: 'protocol',
      width: 150,
      responsive: ['xl'],
      render: (protocol: string) => <Typography.Text code>{protocol}</Typography.Text>,
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 110,
      render: (_value, connector) =>
        configuredIds.has(connector.id) ? (
          <PresetMetaTag color="success">{t('common.configured')}</PresetMetaTag>
        ) : (
          <Button
            type={connector.id === firstEnableId ? 'primary' : 'default'}
            size="small"
            aria-label={`${t('mcp.enable')}：${connector.name}`}
            onClick={() => onEnable(connector)}
          >
            {t('mcp.enable')}
          </Button>
        ),
    },
  ];

  if (loading && connectors.length === 0) {
    return <TableSkeleton rows={6} label={t('mcp.loadingCatalog')} />;
  }

  return (
    <Table<CatalogConnector>
      rowKey="id"
      size="small"
      columns={columns}
      dataSource={connectors}
      loading={loading}
      pagination={{ pageSize: 10, showSizeChanger: false }}
      scroll={{ x: 900 }}
      locale={{
        emptyText: (
          <EmptyState title={t('mcp.catalogEmpty')} description={t('mcp.catalogEmptyDescription')} />
        ),
      }}
      expandable={{
        expandedRowRender: (connector) => <ToolList tools={connector.tools} />,
        rowExpandable: (connector) => connector.tools.length > 0,
        expandRowByClick: false,
      }}
    />
  );
}