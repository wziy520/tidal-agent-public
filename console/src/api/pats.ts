import { ApiError, apiGet, apiPost, requestEnvelope, toastUnlessSilent } from './client';
import { t } from '../i18n';
import type {
  PersonalAccessToken,
  PersonalAccessTokenCreate,
  PersonalAccessTokenIssue,
} from './types';

/**
 * E6a PAT 管理（11-user-selfservice §2）：
 * 创建响应中的明文仅此一次；列表只返回元数据；DELETE /{id} 即时吊销。
 */

export async function list(): Promise<PersonalAccessToken[]> {
  return apiGet<PersonalAccessToken[]>('/auth/pats');
}

export async function create(payload: PersonalAccessTokenCreate): Promise<PersonalAccessTokenIssue> {
  try {
    return await apiPost<PersonalAccessTokenIssue>('/auth/pats', payload);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function revoke(id: string): Promise<PersonalAccessToken> {
  try {
    const body = await requestEnvelope<PersonalAccessToken>(
      `/auth/pats/${encodeURIComponent(id)}`,
      { method: 'DELETE' },
    );
    if (!body.data) throw new ApiError('EmptyData', t('notify.requestFailed'), 200);
    return body.data;
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}