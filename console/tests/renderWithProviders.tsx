import type { ReactElement, ReactNode } from 'react';
import { render, type RenderResult } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { App as AntdApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { RouterProvider, createMemoryRouter } from 'react-router-dom';

type MemoryRouterInstance = ReturnType<typeof createMemoryRouter>;
import type { SessionUser } from '../src/api/types';
import { AuthProvider } from '../src/auth/AuthContext';
import { appRoutes } from '../src/router';
import { appTheme } from '../src/styles/theme';
import { seedSession } from './session';

export function createTestQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0, staleTime: 0 },
      mutations: { retry: false },
    },
  });
}

interface ProviderOptions {
  session?: SessionUser | null;
  queryClient?: QueryClient;
}

export function wrapProviders(ui: ReactNode, options: ProviderOptions = {}): ReactElement {
  const queryClient = options.queryClient ?? createTestQueryClient();
  return (
    <QueryClientProvider client={queryClient}>
      <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }} theme={appTheme}>
        <AntdApp>
          <AuthProvider initialUser={options.session ?? null}>{ui}</AuthProvider>
        </AntdApp>
      </ConfigProvider>
    </QueryClientProvider>
  );
}

export interface RenderWithProvidersResult extends RenderResult {
  queryClient: QueryClient;
}

export function renderWithProviders(
  ui: ReactElement,
  options: ProviderOptions = {},
): RenderWithProvidersResult {
  const queryClient = options.queryClient ?? createTestQueryClient();
  const result = render(wrapProviders(ui, { ...options, queryClient }));
  return { ...result, queryClient };
}

export interface RenderAppOptions extends ProviderOptions {
  initialEntries?: string[];
}

export interface RenderAppResult extends RenderWithProvidersResult {
  router: MemoryRouterInstance;
}

export function renderApp(options: RenderAppOptions = {}): RenderAppResult {
  const queryClient = options.queryClient ?? createTestQueryClient();
  if (options.session) seedSession(options.session);
  const router = createMemoryRouter(appRoutes, {
    initialEntries: options.initialEntries ?? ['/tasks'],
  });
  const result = render(
    <QueryClientProvider client={queryClient}>
      <ConfigProvider locale={zhCN} button={{ autoInsertSpace: false }} theme={appTheme}>
        <AntdApp>
          <AuthProvider initialUser={options.session ?? null}>
            <RouterProvider router={router} />
          </AuthProvider>
        </AntdApp>
      </ConfigProvider>
    </QueryClientProvider>,
  );
  return { ...result, router, queryClient };
}