import type { OpenApiSpec } from '../api/openapi';
import openapiDocument from './openapi.json';

/**
 * 构建期快照：由 FastAPI ``/api/v1/openapi.json`` 生成（契约测试会校验
 * 快照与真实 app.openapi() 完全一致），避免手写文档漂移。
 */
export const openApiSpec = openapiDocument as unknown as OpenApiSpec;