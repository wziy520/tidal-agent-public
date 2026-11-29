import type { SessionUser } from '../src/api/types';
import { tokenStore } from '../src/auth/tokenStore';
import { createMockJwt } from '../src/utils/jwt';

export function seedSession(user: SessionUser): void {
  tokenStore.setSession({
    access_token: createMockJwt({
      sub: user.uid,
      'tidal:tenant': user.tenantId,
      'tidal:role': user.role,
      name: user.displayName,
    }),
    refresh_token: 'refresh-test',
    expires_in: 3600,
    user,
  });
}

export const employeeSession: SessionUser = {
  uid: 'u-employee',
  tenantId: 't-employee',
  role: 'employee',
  displayName: '员工小王',
};

export const platformAdminSession: SessionUser = {
  uid: 'u-platform-admin',
  tenantId: 't-platform',
  role: 'platform-admin',
  displayName: '平台管理员',
};

export const tenantAdminSession: SessionUser = {
  uid: 'u-tenant-admin',
  tenantId: 't-team-data',
  role: 'tenant-admin',
  displayName: '租户管理员',
};

export const auditorSession: SessionUser = {
  uid: 'u-auditor',
  tenantId: 't-platform',
  role: 'auditor',
  displayName: '审计员',
};