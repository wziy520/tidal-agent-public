import { t } from '../i18n';
import { ApiError, resolveApiUrl } from './client';

/** `/api/v1/openapi.json` 是原始 OpenAPI 文档（不走业务信封）。 */
export interface OpenApiSpec {
  openapi: string;
  info: {
    title: string;
    version: string;
    description?: string;
  };
  paths: Record<string, unknown>;
  components?: Record<string, unknown>;
  [key: string]: unknown;
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function isOpenApiSpec(value: unknown): value is OpenApiSpec {
  if (!isObject(value)) return false;
  if (typeof value.openapi !== 'string') return false;
  if (!isObject(value.info) || typeof value.info.title !== 'string') return false;
  return isObject(value.paths);
}

export async function fetchOpenApiSpec(): Promise<OpenApiSpec> {
  let response: Response;
  try {
    response = await fetch(resolveApiUrl('/openapi.json'), {
      headers: { Accept: 'application/json' },
    });
  } catch {
    throw new ApiError('NetworkError', t('errors.noOpenapiNetwork'), 0);
  }
  if (!response.ok) {
    throw new ApiError(
      'OpenApiError',
      t('errors.openapiHttp', { status: response.status }),
      response.status,
    );
  }
  const raw: unknown = await response.json().catch(() => null);
  if (!isOpenApiSpec(raw)) {
    throw new ApiError('InvalidResponse', t('errors.openapiInvalid'), 502);
  }
  return raw;
}