import SwaggerUI from 'swagger-ui-react';
import 'swagger-ui-react/swagger-ui.css';
import type { OpenApiSpec } from '../../api/openapi';

export interface SwaggerViewerProps {
  spec: OpenApiSpec;
}

/** 嵌入 Swagger UI 渲染 /api/v1/openapi.json（spec 由页面预取并校验）。 */
export function SwaggerViewer({ spec }: SwaggerViewerProps) {
  return (
    <div data-testid="swagger-viewer">
      <SwaggerUI
        spec={spec}
        docExpansion="list"
        defaultModelsExpandDepth={-1}
        displayRequestDuration
        filter
        persistAuthorization
      />
    </div>
  );
}