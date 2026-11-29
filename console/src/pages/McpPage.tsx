import { useMemo, useState } from 'react';
import { Alert, Button, Card, Input, Select, Space, Typography } from 'antd';
import {
  MCP_AUTH_META,
  MCP_CATEGORY_META,
  MCP_PRIORITY_META,
  type CatalogConnector,
  type McpAuthModel,
  type McpCategory,
  type McpPriority,
  type UserConnectorConfig,
  type UserConnectorConfigCreate,
} from '../api/types';
import { PageHeader } from '../components/common/PageHeader';
import { CatalogTable } from '../components/mcp/CatalogTable';
import { ConnectorConfigModal } from '../components/mcp/ConnectorConfigModal';
import { MyConnectorList } from '../components/mcp/MyConnectorList';
import { useCredentials } from '../hooks/useCredentials';
import {
  useCreateMyConnector,
  useDeleteMyConnector,
  useMcpCatalog,
  useMyConnectors,
  useUpdateMyConnector,
} from '../hooks/useMcp';
import { t } from '../i18n';
import { notify } from '../utils/notify';

interface ModalState {
  connector: CatalogConnector;
  config: UserConnectorConfig | null;
}

const CATEGORY_OPTIONS = (Object.keys(MCP_CATEGORY_META) as McpCategory[]).map((value) => ({
  value,
  label: MCP_CATEGORY_META[value].label,
}));
const AUTH_OPTIONS = (Object.keys(MCP_AUTH_META) as McpAuthModel[]).map((value) => ({
  value,
  label: MCP_AUTH_META[value].label,
}));
const PRIORITY_OPTIONS = (Object.keys(MCP_PRIORITY_META) as McpPriority[]).map((value) => ({
  value,
  label: MCP_PRIORITY_META[value].label,
}));

export default function McpPage() {
  const catalogQuery = useMcpCatalog();
  const myQuery = useMyConnectors();
  const credentialsQuery = useCredentials();
  const createMutation = useCreateMyConnector();
  const updateMutation = useUpdateMyConnector();
  const deleteMutation = useDeleteMyConnector();

  const [keyword, setKeyword] = useState('');
  const [category, setCategory] = useState<McpCategory | undefined>();
  const [auth, setAuth] = useState<McpAuthModel | undefined>();
  const [priority, setPriority] = useState<McpPriority | undefined>();
  const [modal, setModal] = useState<ModalState | null>(null);

  const catalog = catalogQuery.data ?? [];
  const configs = myQuery.data ?? [];
  const mcpCredentials = useMemo(
    () =>
      (credentialsQuery.data ?? []).filter(
        (credential) => credential.purpose === 'mcp' && credential.status === 'active',
      ),
    [credentialsQuery.data],
  );

  const configuredIds = useMemo(
    () => new Set(configs.map((config) => config.connector_id)),
    [configs],
  );

  const filtered = useMemo(() => {
    const term = keyword.trim().toLowerCase();
    return catalog.filter((connector) => {
      if (category && connector.category !== category) return false;
      if (auth && connector.auth_model !== auth) return false;
      if (priority && connector.priority !== priority) return false;
      if (!term) return true;
      return (
        connector.name.toLowerCase().includes(term) ||
        connector.id.toLowerCase().includes(term) ||
        connector.tools.some((tool) => tool.name.toLowerCase().includes(term))
      );
    });
  }, [catalog, keyword, category, auth, priority]);

  const handleEnable = (connector: CatalogConnector): void => {
    setModal({ connector, config: null });
  };

  const handleEdit = (config: UserConnectorConfig): void => {
    const connector = catalog.find((item) => item.id === config.connector_id);
    if (!connector) {
      notify.error(t('mcp.unknownConnector'));
      return;
    }
    setModal({ connector, config });
  };

  const handleSave = async (payload: UserConnectorConfigCreate): Promise<void> => {
    if (modal?.config) {
      await updateMutation.mutateAsync({
        id: modal.config.id,
        payload: {
          credential_id: payload.credential_id,
          allowed_tools: payload.allowed_tools,
          defaults: payload.defaults,
        },
      });
    } else {
      await createMutation.mutateAsync(payload);
    }
    notify.success(t('mcp.saveDone'));
    setModal(null);
  };

  const handleDelete = async (config: UserConnectorConfig): Promise<void> => {
    try {
      await deleteMutation.mutateAsync(config.id);
      notify.success(t('mcp.deleteDone'));
    } catch {
      // API 层已 toast
    }
  };

  return (
    <div>
      <PageHeader title={t('mcp.title')} subtitle={t('mcp.subtitle')} />

      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <Card
          title={t('mcp.catalogTitle')}
          size="small"
          extra={
            <Button size="small" onClick={() => void catalogQuery.refetch()}>
              {t('common.refresh')}
            </Button>
          }
        >
          <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
            {t('mcp.catalogHint')}
          </Typography.Paragraph>
          <Space size={12} wrap style={{ marginBottom: 8 }}>
            <Input.Search
              allowClear
              aria-label={t('mcp.filterKeyword')}
              placeholder={t('mcp.filterKeywordPlaceholder')}
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
              style={{ width: 260 }}
            />
            <Select
              allowClear
              aria-label={t('mcp.filterCategory')}
              placeholder={t('mcp.allCategories')}
              options={CATEGORY_OPTIONS}
              value={category}
              onChange={(value) => setCategory(value)}
              style={{ width: 160 }}
            />
            <Select
              allowClear
              aria-label={t('mcp.filterAuth')}
              placeholder={t('mcp.allAuth')}
              options={AUTH_OPTIONS}
              value={auth}
              onChange={(value) => setAuth(value)}
              style={{ width: 170 }}
            />
            <Select
              allowClear
              aria-label={t('mcp.filterPriority')}
              placeholder={t('mcp.allPriorities')}
              options={PRIORITY_OPTIONS}
              value={priority}
              onChange={(value) => setPriority(value)}
              style={{ width: 150 }}
            />
          </Space>

          <Typography.Text
            type="secondary"
            role="status"
            aria-live="polite"
            style={{ display: 'block', marginBottom: 8, fontSize: 12 }}
          >
            {t('mcp.catalogCount', { n: filtered.length })}
          </Typography.Text>

          {catalogQuery.isError ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message={t('mcp.loadError')}
              action={
                <Button size="small" onClick={() => void catalogQuery.refetch()}>
                  {t('common.retry')}
                </Button>
              }
            />
          ) : null}

          <CatalogTable
            connectors={filtered}
            configuredIds={configuredIds}
            loading={catalogQuery.isLoading}
            onEnable={handleEnable}
          />
        </Card>

        <Card
          title={t('mcp.myTitle')}
          size="small"
          extra={
            <Button size="small" onClick={() => void myQuery.refetch()}>
              {t('common.refresh')}
            </Button>
          }
        >
          {myQuery.isError ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message={t('mcp.myLoadError')}
              action={
                <Button size="small" onClick={() => void myQuery.refetch()}>
                  {t('common.retry')}
                </Button>
              }
            />
          ) : null}
          <MyConnectorList
            configs={configs}
            catalog={catalog}
            credentials={credentialsQuery.data ?? []}
            loading={myQuery.isLoading}
            onEdit={handleEdit}
            onDelete={handleDelete}
          />
        </Card>
      </Space>

      <ConnectorConfigModal
        open={modal !== null}
        connector={modal?.connector ?? null}
        config={modal?.config ?? null}
        credentials={mcpCredentials}
        credentialsLoading={credentialsQuery.isLoading}
        submitting={createMutation.isPending || updateMutation.isPending}
        onCancel={() => setModal(null)}
        onSubmit={handleSave}
      />
    </div>
  );
}