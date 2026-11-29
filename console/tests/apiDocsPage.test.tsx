import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it, vi } from 'vitest';
import { server } from '../src/mocks/server';
import { renderApp } from './renderWithProviders';
import { employeeSession } from './session';

vi.mock('swagger-ui-react', () => ({
  default: ({
    spec,
  }: {
    spec?: { info?: { title?: string }; paths?: Record<string, unknown> };
  }) => (
    <div data-testid="swagger-stub">
      {`${spec?.info?.title ?? 'no-title'} · ${Object.keys(spec?.paths ?? {}).length} paths`}
    </div>
  ),
}));

describe('API 文档控制台（E6a §3）', () => {
  it('渲染 Swagger UI 规范与 curl/Python/MCP 快速开始示例', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/api-docs'], session: employeeSession });

    expect(
      await screen.findByRole('heading', { name: 'API 与 MCP 接入文档' }, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(await screen.findByTestId('swagger-stub', {}, { timeout: 20000 })).toHaveTextContent(
      /TidalAgent Platform API · \d+ paths/,
    );
    expect(screen.getByText(/export TIDAL_PAT="pat_xxx"/)).toBeInTheDocument();
    expect(screen.getByText(/Authorization: Bearer \$TIDAL_PAT/)).toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: 'Python' }));
    expect(await screen.findByText(/os\.environ\["TIDAL_PAT"\]/)).toBeInTheDocument();

    await user.click(screen.getByRole('tab', { name: 'MCP 客户端' }));
    expect(await screen.findByText(/"mcpServers"/)).toBeInTheDocument();
    expect(screen.getByText(/"url": "https:\/\/tidal\.example\.com\/mcp\/tidal"/)).toBeInTheDocument();
  });

  it('OpenAPI 加载失败时展示错误与重试入口', async () => {
    server.use(
      http.get('*/api/v1/openapi.json', () => HttpResponse.json({}, { status: 404 })),
    );
    renderApp({ initialEntries: ['/api-docs'], session: employeeSession });

    expect(
      await screen.findByText('OpenAPI 文档加载失败', undefined, { timeout: 20000 }),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重试' })).toBeInTheDocument();
  });

  it('未登录访问新路由（含 PAT 页）跳转登录并携带 returnTo', async () => {
    const { router } = renderApp({ initialEntries: ['/settings/api-keys'], session: null });

    expect(await screen.findByRole('heading', { name: '登录' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/login');
    expect(router.state.location.search).toContain('returnTo=%2Fsettings%2Fapi-keys');
  });
});