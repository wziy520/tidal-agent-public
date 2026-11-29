import type { LoginResponse } from '../api/types';

/**
 * 会话令牌存储（05-console §7）：
 * - access token 只放内存，避免 XSS 持久化窃取；
 * - refresh token 在开发态放 sessionStorage；生产由 apiserver HttpOnly Cookie 承载。
 */

const REFRESH_STORAGE_KEY = 'tidal.refresh.v1';

let accessToken: string | null = null;
let refreshToken: string | null = null;
let expiresAt: number | null = null;

function readRefreshFromStorage(): string | null {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage.getItem(REFRESH_STORAGE_KEY) : null;
  } catch {
    return null;
  }
}

function writeRefreshToStorage(token: string | null): void {
  try {
    if (typeof window === 'undefined') return;
    if (token) window.sessionStorage.setItem(REFRESH_STORAGE_KEY, token);
    else window.sessionStorage.removeItem(REFRESH_STORAGE_KEY);
  } catch {
    // 存储不可用时退化为内存令牌，不阻塞登录
  }
}

export const tokenStore = {
  get accessToken(): string | null {
    return accessToken;
  },
  get expiresAt(): number | null {
    return expiresAt;
  },
  getRefreshToken(): string | null {
    return refreshToken ?? readRefreshFromStorage();
  },
  hasRefreshToken(): boolean {
    return Boolean(this.getRefreshToken());
  },
  setSession(response: LoginResponse): void {
    accessToken = response.access_token;
    refreshToken = response.refresh_token;
    expiresAt = Date.now() + response.expires_in * 1000;
    writeRefreshToStorage(response.refresh_token);
  },
  saveRefreshToken(token: string | null): void {
    refreshToken = token;
    writeRefreshToStorage(token);
  },
  clear(): void {
    accessToken = null;
    refreshToken = null;
    expiresAt = null;
    writeRefreshToStorage(null);
  },
  isExpired(clockSkewSeconds = 30): boolean {
    if (!accessToken) return true;
    if (expiresAt === null) return false;
    return Date.now() >= expiresAt - clockSkewSeconds * 1000;
  },
};