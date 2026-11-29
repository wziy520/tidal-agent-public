import { tokenStore } from '../auth/tokenStore';
import { t } from '../i18n';
import { notify } from '../utils/notify';
import { toLoginResponse } from './sessionDto';
import type { ApiEnvelope, LoginApiResponse, LoginResponse, Page, PageMeta } from './types';

/**
 * 统一 fetch 封装（05-console §6.1）：
 * 拼 base URL、注入 Bearer、解包信封、错误归一成 ApiError。
 * 组件层永远不直接调用 fetch；401 触发单飞刷新，失败后广播 unauthorized。
 */

export const API_BASE: string = import.meta.env.VITE_API_BASE ?? '/api/v1';
const REQUEST_TIMEOUT_MS = 15_000;

export class ApiError extends Error {
  constructor(
    public readonly code: string,
    message: string,
    public readonly status: number,
    public readonly requestId?: string,
    public readonly details?: unknown,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

const unauthorized = new EventTarget();

export function onUnauthorized(fn: () => void): () => void {
  const handler = (): void => fn();
  unauthorized.addEventListener('unauthorized', handler);
  return () => unauthorized.removeEventListener('unauthorized', handler);
}

export function resolveApiUrl(path: string): string {
  if (/^https?:\/\//.test(API_BASE)) return `${API_BASE}${path}`;
  const origin = typeof window !== 'undefined' ? window.location.origin : 'http://localhost';
  return `${origin}${API_BASE}${path}`;
}

export interface ApiRequestInit extends RequestInit {
  /** 刷新/登录请求不触发 401 自动刷新，避免递归。 */
  skipAuthRefresh?: boolean;
}

export function buildQuery(query: Record<string, unknown>): string {
  const params = new URLSearchParams();
  Object.entries(query).forEach(([key, value]) => {
    if (value === undefined || value === null || value === '') return;
    params.set(key, String(value));
  });
  const qs = params.toString();
  return qs ? `?${qs}` : '';
}

let refreshInFlight: Promise<LoginResponse> | null = null;

/** 单飞刷新：并发 401 只发一次 /auth/refresh。 */
export function refreshSession(): Promise<LoginResponse> {
  if (refreshInFlight) return refreshInFlight;
  const run = performRefresh().finally(() => {
    refreshInFlight = null;
  });
  refreshInFlight = run;
  return run;
}

async function performRefresh(): Promise<LoginResponse> {
  const refreshToken = tokenStore.getRefreshToken();
  if (!refreshToken) {
    throw new ApiError('AUTH_REQUIRED', t('login.expired'), 401);
  }
  try {
    const envelope = await requestEnvelope<LoginApiResponse>('/auth/refresh', {
      method: 'POST',
      body: JSON.stringify({ refresh_token: refreshToken }),
      skipAuthRefresh: true,
    });
    if (!envelope.data) throw new ApiError('AUTH_REQUIRED', t('login.expired'), 401);
    const session = toLoginResponse(envelope.data);
    tokenStore.setSession(session);
    return session;
  } catch (error) {
    tokenStore.clear();
    throw error;
  }
}

function normalizeNetworkError(error: unknown): ApiError {
  if (error instanceof ApiError) return error;
  if (error instanceof Error) {
    if (error.name === 'AbortError') {
      return new ApiError('Timeout', t('notify.timeout'), 0);
    }
    if (error.name === 'TypeError') {
      return new ApiError('NetworkError', t('notify.networkError'), 0);
    }
    return new ApiError('NetworkError', error.message || t('notify.networkError'), 0);
  }
  return new ApiError('NetworkError', t('notify.networkError'), 0);
}

export async function requestEnvelope<T>(
  path: string,
  init: ApiRequestInit = {},
  allowRefresh = true,
): Promise<ApiEnvelope<T>> {
  const { skipAuthRefresh, headers, ...rest } = init;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeoutPromise = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(
      () => reject(new ApiError('Timeout', t('notify.timeout'), 0)),
      REQUEST_TIMEOUT_MS,
    );
  });
  const isFormData = typeof FormData !== 'undefined' && rest.body instanceof FormData;
  try {
    // 用 Promise.race 实现超时，避免 jsdom AbortSignal 与 Node undici fetch 实例不兼容。
    const fetchPromise = fetch(resolveApiUrl(path), {
      ...rest,
      headers: {
        ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
        Accept: 'application/json',
        // Cookie 会话的写操作要求该 CSRF 头（auth/deps.py）。
        'X-Requested-With': 'XMLHttpRequest',
        ...(tokenStore.accessToken ? { Authorization: `Bearer ${tokenStore.accessToken}` } : {}),
        ...(headers as Record<string, string> | undefined),
      },
    });
    fetchPromise.catch(() => undefined);
    const response = await Promise.race([fetchPromise, timeoutPromise]);
    const requestId = response.headers.get('X-Request-Id') ?? undefined;
    const rawBody = (await response.json().catch(() => null)) as ApiEnvelope<T> | null;

    if (response.status === 401) {
      if (allowRefresh && !skipAuthRefresh && tokenStore.hasRefreshToken()) {
        try {
          await refreshSession();
          return await requestEnvelope<T>(path, init, false);
        } catch {
          // 刷新失败，继续走统一 unauthorized
        }
      }
      const err = rawBody?.error ?? { code: 'AUTH_REQUIRED', message: t('login.expired') };
      if (skipAuthRefresh) {
        // 登录/刷新场景保留服务端错误文案，不广播全局 unauthorized
        throw new ApiError(err.code, err.message, 401, requestId);
      }
      tokenStore.clear();
      unauthorized.dispatchEvent(new Event('unauthorized'));
      throw new ApiError(err.code, err.message, 401, requestId);
    }

    if (!rawBody) {
      throw new ApiError('InvalidResponse', t('notify.requestFailed'), response.status, requestId);
    }
    const body = rawBody;

    if (!response.ok || !body.success || body.error) {
      const err = body.error ?? { code: `HTTP_${response.status}`, message: t('notify.requestFailed') };
      throw new ApiError(
        err.code,
        err.message,
        response.status,
        requestId,
        err.details ?? body.data,
      );
    }
    return body;
  } catch (error) {
    throw normalizeNetworkError(error);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

async function requestTextOnce(path: string): Promise<string> {
  const response = await fetch(resolveApiUrl(path), {
    headers: {
      Accept: 'text/plain',
      'X-Requested-With': 'XMLHttpRequest',
      ...(tokenStore.accessToken
        ? { Authorization: `Bearer ${tokenStore.accessToken}` }
        : {}),
    },
  });
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as ApiEnvelope<unknown> | null;
    const err = body?.error ?? {
      code: `HTTP_${response.status}`,
      message: t('notify.requestFailed'),
    };
    throw new ApiError(
      err.code,
      err.message,
      response.status,
      response.headers.get('X-Request-Id') ?? undefined,
    );
  }
  return response.text();
}

/** 原始文本响应（下载日志等非信封响应），仍注入认证与 CSRF 头。 */
export async function requestText(path: string): Promise<string> {
  try {
    return await requestTextOnce(path);
  } catch (error) {
    let failure: unknown = error;
    if (
      error instanceof ApiError &&
      error.status === 401 &&
      tokenStore.hasRefreshToken()
    ) {
      try {
        await refreshSession();
        return await requestTextOnce(path);
      } catch (retryError) {
        failure = retryError;
      }
    }
    if (failure instanceof ApiError && failure.status === 401) {
      tokenStore.clear();
      unauthorized.dispatchEvent(new Event('unauthorized'));
    }
    throw failure;
  }
}

export async function apiGet<T>(path: string): Promise<T> {
  const body = await requestEnvelope<T>(path);
  if (body.data === null) throw new ApiError('EmptyData', t('notify.requestFailed'), 200);
  return body.data;
}

export async function apiPost<T>(path: string, payload: unknown, headers?: Record<string, string>): Promise<T> {
  const body = await requestEnvelope<T>(path, {
    method: 'POST',
    body: JSON.stringify(payload),
    headers,
  });
  if (body.data === null) throw new ApiError('EmptyData', t('notify.requestFailed'), 200);
  return body.data;
}

export async function apiPatch<T>(path: string, payload: unknown): Promise<T> {
  const body = await requestEnvelope<T>(path, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
  if (body.data === null) throw new ApiError('EmptyData', t('notify.requestFailed'), 200);
  return body.data;
}

export async function apiPut<T>(path: string, payload: unknown): Promise<T> {
  const body = await requestEnvelope<T>(path, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
  if (body.data === null) throw new ApiError('EmptyData', t('notify.requestFailed'), 200);
  return body.data;
}

export async function getPage<T>(path: string, query: Record<string, unknown>): Promise<Page<T>> {
  const body = await requestEnvelope<T[]>(`${path}${buildQuery(query)}`);
  const fallbackMeta: PageMeta = {
    total: 0,
    page: typeof query.page === 'number' ? query.page : 1,
    limit: typeof query.limit === 'number' ? query.limit : 20,
  };
  return { items: body.data ?? [], meta: body.meta ?? fallbackMeta };
}

/** 业务错误 toast（401 不 toast，交给认证层跳登录）。 */
export function toastUnlessSilent(error: unknown): void {
  if (error instanceof ApiError) {
    if (error.status === 401) return;
    if (error.status === 403) {
      notify.error(t('notify.forbidden'));
      return;
    }
    if (error.status === 409) {
      notify.error(error.message || t('notify.conflict'));
      return;
    }
    if (error.status === 429) {
      notify.error(t('notify.quotaExceeded'));
      return;
    }
    if (error.status === 502) {
      notify.error(t('notify.upstream'));
      return;
    }
    notify.error(error.message || t('notify.requestFailed'));
    return;
  }
  notify.error(t('notify.requestFailed'));
}

export function isUnauthorizedError(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401;
}