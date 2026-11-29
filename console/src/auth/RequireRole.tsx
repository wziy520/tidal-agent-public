import type { ComponentType, ReactNode } from 'react';
import { Navigate, useLocation } from 'react-router-dom';
import { ForbiddenPage } from '../components/common/ForbiddenPage';
import { PageSkeleton } from '../components/common/PageSkeleton';
import type { Role } from '../api/types';
import { useAuth } from './useAuth';

export interface RequireRoleProps {
  roles: Role[];
  children: ReactNode;
}

function loginPath(pathname: string, search: string): string {
  return `/login?returnTo=${encodeURIComponent(pathname + search)}`;
}

export function RequireAuth({ children }: { children: ReactNode }) {
  const { user, initializing } = useAuth();
  const location = useLocation();
  if (initializing) return <PageSkeleton />;
  if (!user) return <Navigate to={loginPath(location.pathname, location.search)} replace />;
  return <>{children}</>;
}

/** 已登录但角色不足时渲染 403（不跳登录，避免用户误以为掉线）。 */
export function RequireRole({ roles, children }: RequireRoleProps) {
  const { user, initializing } = useAuth();
  const location = useLocation();
  if (initializing) return <PageSkeleton />;
  if (!user) return <Navigate to={loginPath(location.pathname, location.search)} replace />;
  if (!roles.includes(user.role)) return <ForbiddenPage required={roles} current={user.role} />;
  return <>{children}</>;
}

export function withRole<P extends object>(
  Component: ComponentType<P>,
  roles: Role[],
): ComponentType<P> {
  const RoleGuarded = (props: P) => (
    <RequireRole roles={roles}>
      <Component {...props} />
    </RequireRole>
  );
  RoleGuarded.displayName = `withRole(${Component.displayName ?? Component.name ?? 'Component'})`;
  return RoleGuarded;
}