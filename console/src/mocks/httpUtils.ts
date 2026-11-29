import { delay, HttpResponse } from 'msw';
import type { ApiEnvelope, PageMeta, SessionUser } from '../api/types';
import { sessionUserFromToken } from '../utils/jwt';

const MOCK_DELAY_MS = Number(import.meta.env.VITE_USE_MOCK_DELAY ?? 0);

export async function maybeDelay(): Promise<void> {
  if (MOCK_DELAY_MS > 0) await delay(MOCK_DELAY_MS);
}

export function ok<T>(data: T, meta: PageMeta | null = null): ApiEnvelope<T> {
  return { success: true, data, error: null, meta };
}

export function fail(
  code: string,
  message: string,
  status: number,
  details: unknown = undefined,
) {
  return HttpResponse.json(
    {
      success: false,
      data: null,
      error: details === undefined ? { code, message } : { code, message, details },
      meta: null,
    } satisfies ApiEnvelope<unknown>,
    { status },
  );
}

export function respondOk<T>(data: T, meta: PageMeta | null = null, status = 200) {
  return HttpResponse.json(ok(data, meta), { status });
}

export function requireUser(request: Request): SessionUser | null {
  const header = request.headers.get('Authorization');
  if (!header?.startsWith('Bearer ')) return null;
  return sessionUserFromToken(header.slice(7));
}