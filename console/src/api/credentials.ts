import { apiGet, apiPost, requestEnvelope, toastUnlessSilent } from './client';
import type { Credential, CredentialCreate } from './types';

/** 凭据管理（01a §13.3）：注册 / 本人元数据列表 / 吊销。响应永不含密文。 */
export async function list(): Promise<Credential[]> {
  return apiGet<Credential[]>('/credentials');
}

export async function register(payload: CredentialCreate): Promise<Credential> {
  try {
    return await apiPost<Credential>('/credentials', payload);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function revoke(id: string): Promise<void> {
  try {
    await requestEnvelope<Credential>(`/credentials/${encodeURIComponent(id)}`, { method: 'DELETE' });
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}