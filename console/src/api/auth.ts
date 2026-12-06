import { t } from '../i18n';
import { requestEnvelope, refreshSession } from './client';
import { toLoginResponse, toSessionUser } from './sessionDto';
import type {
  LoginApiResponse,
  LoginResponse,
  Role,
  SessionUser,
  SessionUserDto,
} from './types';

export { refreshSession };

/** 开发态登录：契约字段是 ``uid``（后端保留 ``username`` 别名）。 */
export async function devLogin(username: string, role?: Role): Promise<LoginResponse> {
  const envelope = await requestEnvelope<LoginApiResponse>('/auth/dev-login', {
    method: 'POST',
    // The role is only sent by the dev quick-login buttons; the backend still
    // gates every operation by that role, so this grants nothing extra.
    body: JSON.stringify(role ? { uid: username, role } : { uid: username }),
    skipAuthRefresh: true,
  });
  if (!envelope.data) throw new Error(t('errors.loginNoToken'));
  return toLoginResponse(envelope.data);
}

/** 当前会话用户（Cookie 或 Bearer 均可）。 */
export async function getMe(): Promise<SessionUser> {
  const envelope = await requestEnvelope<SessionUserDto>('/auth/me');
  if (!envelope.data) throw new Error(t('errors.sessionEmpty'));
  return toSessionUser(envelope.data);
}

/** 清除 HttpOnly Cookie 会话；同时吊销 refresh token（若持有）。 */
export async function logout(refreshToken: string | null): Promise<void> {
  await requestEnvelope<{ logged_out: boolean }>('/auth/logout', {
    method: 'POST',
    body: JSON.stringify(refreshToken ? { refresh_token: refreshToken } : {}),
    skipAuthRefresh: true,
  });
}