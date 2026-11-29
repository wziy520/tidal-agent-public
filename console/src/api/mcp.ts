import { apiGet, apiPost, apiPut, requestEnvelope, toastUnlessSilent } from './client';
import type {
  CatalogConnector,
  ConnectorToolsResponse,
  UserConnectorConfig,
  UserConnectorConfigCreate,
  UserConnectorConfigUpdate,
} from './types';

/**
 * E6a MCP 自助配置（11-user-selfservice §1）：
 * 目录只读；我的连接器按 owner_uid 强绑定；工具发现经 mcp-gateway tools/list。
 */

export async function getCatalog(): Promise<CatalogConnector[]> {
  // 后端把目录统计放在信封 meta，data 为连接器数组（与其它列表端点一致）。
  return apiGet<CatalogConnector[]>('/mcp/catalog');
}

export async function listMyConnectors(): Promise<UserConnectorConfig[]> {
  return apiGet<UserConnectorConfig[]>('/mcp/my-connectors');
}

export async function createMyConnector(
  payload: UserConnectorConfigCreate,
): Promise<UserConnectorConfig> {
  try {
    return await apiPost<UserConnectorConfig>('/mcp/my-connectors', payload);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function updateMyConnector(
  id: string,
  payload: UserConnectorConfigUpdate,
): Promise<UserConnectorConfig> {
  try {
    return await apiPut<UserConnectorConfig>(
      `/mcp/my-connectors/${encodeURIComponent(id)}`,
      payload,
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function deleteMyConnector(id: string): Promise<void> {
  try {
    await requestEnvelope<UserConnectorConfig>(
      `/mcp/my-connectors/${encodeURIComponent(id)}`,
      { method: 'DELETE' },
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function discoverTools(configId: string): Promise<ConnectorToolsResponse> {
  try {
    return await apiGet<ConnectorToolsResponse>(
      `/mcp/my-connectors/${encodeURIComponent(configId)}/tools`,
    );
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}