import type { Role, SessionUser } from '../api/types';

export interface JwtClaims {
  sub?: string;
  exp?: number;
  'tidal:tenant'?: string;
  'tidal:role'?: Role;
  name?: string;
  [key: string]: unknown;
}

const ROLES: readonly Role[] = ['employee', 'tenant-admin', 'platform-admin', 'auditor'];

function bytesToBinary(bytes: Uint8Array): string {
  let binary = '';
  bytes.forEach((byte) => {
    binary += String.fromCharCode(byte);
  });
  return binary;
}

function base64UrlDecode(segment: string): string {
  const normalized = segment.replace(/-/g, '+').replace(/_/g, '/');
  const padded = normalized.padEnd(Math.ceil(normalized.length / 4) * 4, '=');
  const binary = atob(padded);
  const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
  return new TextDecoder().decode(bytes);
}

function base64UrlEncode(value: string): string {
  const bytes = new TextEncoder().encode(value);
  return btoa(bytesToBinary(bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

/** 仅用于 UI 展示与角色守卫；签名校验永远在服务端。 */
export function decodeJwtClaims(token: string): JwtClaims | null {
  const parts = token.split('.');
  if (parts.length < 2) return null;
  try {
    const parsed: unknown = JSON.parse(base64UrlDecode(parts[1]));
    if (!parsed || typeof parsed !== 'object') return null;
    return parsed as JwtClaims;
  } catch {
    return null;
  }
}

export function sessionUserFromToken(token: string): SessionUser | null {
  const claims = decodeJwtClaims(token);
  if (!claims || typeof claims.sub !== 'string') return null;
  const tenantId = typeof claims['tidal:tenant'] === 'string' ? claims['tidal:tenant'] : claims.sub;
  const rawRole = claims['tidal:role'];
  const role: Role = roleIsValid(rawRole) ? rawRole : 'employee';
  const displayName = typeof claims.name === 'string' && claims.name.length > 0 ? claims.name : claims.sub;
  return { uid: claims.sub, tenantId, role, displayName };
}

export function roleIsValid(value: unknown): value is Role {
  return typeof value === 'string' && (ROLES as readonly string[]).includes(value);
}

export function isTokenExpired(token: string, clockSkewSeconds = 30): boolean {
  const claims = decodeJwtClaims(token);
  if (!claims || typeof claims.exp !== 'number') return false;
  return Date.now() >= claims.exp * 1000 - clockSkewSeconds * 1000;
}

export function createMockJwt(payload: JwtClaims): string {
  const header = base64UrlEncode(JSON.stringify({ alg: 'HS256', typ: 'JWT' }));
  const body = base64UrlEncode(
    JSON.stringify({ exp: Math.floor(Date.now() / 1000) + 3600, ...payload }),
  );
  return `${header}.${body}.dev-signature`;
}