import { http, HttpResponse } from 'msw';
import { openApiSpec } from './openapiSpec';

/** E6a `/api/v1/openapi.json`：原始文档，不走业务信封。 */
export const openapiHandlers = [
  http.get('*/api/v1/openapi.json', () => HttpResponse.json(openApiSpec)),
];