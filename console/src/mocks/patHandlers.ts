import { http } from 'msw';
import type { PatScope, PersonalAccessToken, PersonalAccessTokenIssue } from '../api/types';
import { PAT_SCOPES } from '../api/types';
import { createUuid } from '../utils/idempotency';
import { fail, maybeDelay, requireUser, respondOk } from './httpUtils';

/**
 * E6a PAT mock（11-user-selfservice §2），严格镜像后端：
 * - 创建响应 `{token, pat}`，明文只出现一次；
 * - 列表/吊销只返回元数据，并带 owner_uid；
 * - 吊销是幂等的（重复 DELETE 仍 200，revoked=true）；
 * - 只有 owner 可吊销，跨用户 403。
 */

const MINUTE = 60_000;
const DEFAULT_TTL_DAYS = 90;
const MAX_TTL_DAYS = 365;

function iso(offsetMs: number): string {
  return new Date(Date.now() + offsetMs).toISOString();
}

function minutesAgo(minutes: number): string {
  return iso(-minutes * MINUTE);
}

export function createPats(): PersonalAccessToken[] {
  return [
    {
      id: 'pat-ci',
      owner_uid: 'u-employee',
      name: 'nightly-ci',
      scopes: ['tasks:read', 'tasks:write'],
      expires_at: iso(30 * 24 * 60 * MINUTE),
      last_used_at: minutesAgo(12),
      revoked: false,
      revoked_at: null,
      created_at: minutesAgo(60 * 24 * 8),
    },
    {
      id: 'pat-expired',
      owner_uid: 'u-employee',
      name: 'old-script',
      scopes: ['tasks:read'],
      expires_at: minutesAgo(60 * 24),
      last_used_at: minutesAgo(60 * 48),
      revoked: false,
      revoked_at: null,
      created_at: minutesAgo(60 * 24 * 60),
    },
    {
      id: 'pat-platform',
      owner_uid: 'u-platform-admin',
      name: 'platform-automation',
      scopes: ['tasks:read', 'credentials:write'],
      expires_at: iso(90 * 24 * 60 * MINUTE),
      last_used_at: null,
      revoked: false,
      revoked_at: null,
      created_at: minutesAgo(60 * 24 * 2),
    },
  ];
}

function pseudoHash(value: string): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x01000193;
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    h1 = Math.imul(h1 ^ code, 0x01000193);
    h2 = Math.imul(h2 ^ code, 0x85ebca6b);
  }
  const part = (n: number): string => (n >>> 0).toString(16).padStart(8, '0');
  return `${part(h1)}${part(h2)}`.repeat(4);
}

function issueToken(userId: string): string {
  const random = createUuid().replace(/-/g, '') + createUuid().replace(/-/g, '');
  return `pat_${userId}_${random.slice(0, 32)}`;
}

let pats: PersonalAccessToken[] = createPats();
/** 仅保留哈希；mock 也绝不持久化或回传明文。 */
const tokenHashes = new Map<string, string>();

export function resetPatStore(): void {
  pats = createPats();
  tokenHashes.clear();
}

export const patHandlers = [
  http.get('*/api/v1/auth/pats', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    return respondOk(
      pats
        .filter((pat) => pat.owner_uid === user.uid)
        .sort((a, b) => b.created_at.localeCompare(a.created_at)),
    );
  }),

  http.post('*/api/v1/auth/pats', async ({ request }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
    if (!body || typeof body !== 'object') return fail('VALIDATION_ERROR', '请求体必须是对象', 400);

    const name = typeof body.name === 'string' ? body.name.trim() : '';
    if (name.length < 1 || name.length > 100) {
      return fail('VALIDATION_ERROR', '名称长度为 1–100 个字符', 400);
    }

    const rawScopes = Array.isArray(body.scopes) ? body.scopes : [];
    const scopes = rawScopes.filter(
      (scope): scope is PatScope =>
        typeof scope === 'string' && (PAT_SCOPES as readonly string[]).includes(scope),
    );
    if (rawScopes.length > 0 && scopes.length === 0) {
      return fail('VALIDATION_ERROR', '至少选择一个有效 scope', 400);
    }
    const unknownScope = rawScopes.find(
      (scope) => typeof scope === 'string' && !(PAT_SCOPES as readonly string[]).includes(scope),
    );
    if (unknownScope) return fail('VALIDATION_ERROR', `非法 scope：${String(unknownScope)}`, 400);

    const days =
      body.expires_in_days === undefined || body.expires_in_days === null
        ? DEFAULT_TTL_DAYS
        : body.expires_in_days;
    if (typeof days !== 'number' || !Number.isFinite(days) || days < 1 || days > MAX_TTL_DAYS) {
      return fail('VALIDATION_ERROR', `有效期必须为 1–${MAX_TTL_DAYS} 天`, 400);
    }

    const now = new Date();
    const pat: PersonalAccessToken = {
      id: createUuid().replace(/-/g, ''),
      owner_uid: user.uid,
      name,
      scopes: scopes.length > 0 ? [...new Set(scopes)] : ['tasks:read', 'tasks:write'],
      expires_at: new Date(now.getTime() + days * 86_400_000).toISOString(),
      last_used_at: null,
      revoked: false,
      revoked_at: null,
      created_at: now.toISOString(),
    };
    const token = issueToken(user.uid);
    tokenHashes.set(pat.id, pseudoHash(token));
    pats = [pat, ...pats];
    const issue: PersonalAccessTokenIssue = { token, pat };
    return respondOk(issue, null, 201);
  }),

  http.delete('*/api/v1/auth/pats/:id', async ({ request, params }) => {
    await maybeDelay();
    const user = requireUser(request);
    if (!user) return fail('AUTH_REQUIRED', '未登录或令牌缺失', 401);
    const pat = pats.find((item) => item.id === String(params.id));
    if (!pat) return fail('NOT_FOUND', 'PAT 不存在', 404);
    if (pat.owner_uid !== user.uid) {
      // 后端按 (id, owner_uid) 查找；非 owner 得到 404，避免泄露存在性。
      return fail('NOT_FOUND', 'PAT 不存在', 404);
    }
    const next: PersonalAccessToken = {
      ...pat,
      revoked: true,
      revoked_at: pat.revoked_at ?? new Date().toISOString(),
    };
    pats = pats.map((item) => (item.id === next.id ? next : item));
    return respondOk(next);
  }),
];