import type { LoginApiResponse, LoginResponse, SessionUser, SessionUserDto } from './types';

/**
 * 后端会话 DTO（snake_case）→ 控制台视图模型（camelCase）。
 * 映射集中在此，组件永远不直接消费后端 DTO。
 */
export function toSessionUser(dto: SessionUserDto): SessionUser {
  return {
    uid: dto.uid,
    tenantId: dto.tenant_id,
    role: dto.role,
    displayName: dto.display_name || dto.uid,
  };
}

export function toLoginResponse(dto: LoginApiResponse): LoginResponse {
  return {
    access_token: dto.access_token,
    refresh_token: dto.refresh_token,
    expires_in: dto.expires_in,
    user: toSessionUser(dto.user),
  };
}