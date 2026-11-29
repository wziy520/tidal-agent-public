import {
  createContext,
  useCallback,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { devLogin, getMe, logout as logoutApi, refreshSession } from '../api/auth';
import { onUnauthorized } from '../api/client';
import type { Role, SessionUser } from '../api/types';
import { tokenStore } from './tokenStore';

export interface AuthContextValue {
  user: SessionUser | null;
  initializing: boolean;
  isAuthenticated: boolean;
  login: (username: string, role?: Role) => Promise<void>;
  logout: () => Promise<void>;
  hasRole: (...roles: Role[]) => boolean;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

export interface AuthProviderProps {
  children: ReactNode;
  /** 仅测试/SSR 用：显式注入会话，跳过启动刷新。undefined 表示走真实引导。 */
  initialUser?: SessionUser | null;
}

export function AuthProvider({ children, initialUser }: AuthProviderProps) {
  const injected = initialUser !== undefined;
  const [user, setUser] = useState<SessionUser | null>(initialUser ?? null);
  const [initializing, setInitializing] = useState(!injected);

  useEffect(() => {
    if (injected) return undefined;
    let cancelled = false;
    const bootstrap = async (): Promise<void> => {
      if (tokenStore.hasRefreshToken()) {
        try {
          const session = await refreshSession();
          if (!cancelled) setUser(session.user);
          if (!cancelled) setInitializing(false);
          return;
        } catch {
          // A stale/rotated refresh token must not hide a valid OAuth2 cookie
          // session; fall through to /auth/me before declaring the user out.
          tokenStore.clear();
        }
      }
      // OAuth2 回跳只留下 HttpOnly Cookie；用 /auth/me 建立内存会话。
      try {
        const cookieUser = await getMe();
        if (!cancelled) setUser(cookieUser);
      } catch {
        // 无 Cookie 会话：保持未登录态。
      }
      if (!cancelled) setInitializing(false);
    };
    void bootstrap();
    return () => {
      cancelled = true;
    };
  }, [injected]);

  useEffect(
    () =>
      onUnauthorized(() => {
        tokenStore.clear();
        setUser(null);
      }),
    [],
  );

  const login = useCallback(
    async (username: string, role?: Role): Promise<void> => {
      const session = await devLogin(username, role);
      tokenStore.setSession(session);
      setUser(session.user);
    },
    [],
  );

  const logout = useCallback(async (): Promise<void> => {
    const refreshToken = tokenStore.getRefreshToken();
    try {
      await logoutApi(refreshToken);
    } catch {
      // 服务端不可达时仍在本地登出。
    }
    tokenStore.clear();
    setUser(null);
  }, []);

  const hasRole = useCallback(
    (...roles: Role[]): boolean => (user ? roles.includes(user.role) : false),
    [user],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      initializing,
      isAuthenticated: user !== null,
      login,
      logout,
      hasRole,
    }),
    [user, initializing, login, logout, hasRole],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}