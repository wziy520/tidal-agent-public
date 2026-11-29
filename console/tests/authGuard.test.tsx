import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { AuthProvider } from '../src/auth/AuthContext';
import { useAuth } from '../src/auth/useAuth';
import { withRole } from '../src/auth/RequireRole';
import { server } from '../src/mocks/server';
import { tokenStore } from '../src/auth/tokenStore';
import {
  auditorSession,
  employeeSession,
  platformAdminSession,
  tenantAdminSession,
} from './session';
import { renderApp, renderWithProviders } from './renderWithProviders';

const AdminOnlyButton = withRole(
  function AdminOnlyButtonInner() {
    return <button type="button">管理按钮</button>;
  },
  ['platform-admin'],
);

const BootstrapProbe = () => {
  const { user, initializing } = useAuth();
  return <span>{initializing ? '初始化中' : (user?.displayName ?? '未登录')}</span>;
};

const SessionProbe = () => {
  const { user, hasRole } = useAuth();
  return (
    <div>
      <span>{user?.displayName ?? '未登录'}</span>
      <span>{hasRole('platform-admin') ? '是管理员' : '非管理员'}</span>
    </div>
  );
};

describe('角色守卫与会话（TC-03/TC-04）', () => {
  it('未登录访问受保护路由跳登录并携带 returnTo', async () => {
    const { router } = renderApp({ initialEntries: ['/admin'], session: null });
    expect(await screen.findByRole('heading', { name: '登录' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/login');
    expect(router.state.location.search).toContain('returnTo=%2Fadmin');
  });

  it('employee 访问 /admin 显示 403 而非跳登录', async () => {
    renderApp({ initialEntries: ['/admin'], session: employeeSession });
    expect(await screen.findByText('无访问权限')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: '登录' })).not.toBeInTheDocument();
    expect(screen.queryByText('员工个人租户')).not.toBeInTheDocument();
  });

  it('platform-admin 访问 /admin 自动进入租户页并可编辑配额', async () => {
    renderApp({ initialEntries: ['/admin'], session: platformAdminSession });
    expect(await screen.findByText('员工个人租户', undefined, { timeout: 20000 })).toBeInTheDocument();
    const editButtons = await screen.findAllByRole('button', { name: '编辑配额' }, { timeout: 20000 });
    expect(editButtons[0]).toBeEnabled();
  });

  it('tenant-admin 只能只读查看租户配额', async () => {
    renderApp({ initialEntries: ['/admin/tenants'], session: tenantAdminSession });
    const editButtons = await screen.findAllByRole('button', { name: '编辑配额' }, { timeout: 20000 });
    expect(editButtons[0]).toBeDisabled();
  });

  it('auditor 访问 /admin 只落到审计日志', async () => {
    renderApp({ initialEntries: ['/admin'], session: auditorSession });
    expect((await screen.findAllByText('task.submitted', undefined, { timeout: 20000 })).length).toBeGreaterThan(0);
    expect(screen.queryByText('员工个人租户')).not.toBeInTheDocument();
  });

  it('withRole HOC 对无权限角色隐藏按钮', () => {
    renderWithProviders(
      <MemoryRouter>
        <AdminOnlyButton />
      </MemoryRouter>,
      { session: employeeSession },
    );
    expect(screen.queryByRole('button', { name: '管理按钮' })).not.toBeInTheDocument();
    expect(screen.getByText('无访问权限')).toBeInTheDocument();
  });

  it('withRole HOC 对 platform-admin 放行', () => {
    renderWithProviders(
      <MemoryRouter>
        <AdminOnlyButton />
      </MemoryRouter>,
      { session: platformAdminSession },
    );
    expect(screen.getByRole('button', { name: '管理按钮' })).toBeInTheDocument();
  });

  it('快捷账号携带角色登录（平台管理员不再降级为员工）', async () => {
    const user = userEvent.setup();
    let submitted: Record<string, unknown> | null = null;
    server.use(
      http.post('*/api/v1/auth/dev-login', async ({ request }) => {
        submitted = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({
          success: true,
          data: {
            access_token: 'issued-token',
            refresh_token: 'issued-refresh',
            token_type: 'bearer',
            expires_in: 3600,
            user: {
              uid: 'u-platform-admin',
              tenant_id: 't-platform',
              role: 'platform-admin',
              display_name: '平台管理员',
              scopes: [],
            },
          },
          error: null,
          meta: null,
        });
      }),
    );
    renderApp({ initialEntries: ['/login'], session: null });
    await user.click(await screen.findByRole('button', { name: /平台管理员/ }));
    await waitFor(() => expect(submitted).not.toBeNull());
    expect(submitted).toMatchObject({ uid: 'admin', role: 'platform-admin' });
  });

  it('登录成功后写入内存 access token 并按 returnTo 跳转', async () => {
    const user = userEvent.setup();
    const { router } = renderApp({
      initialEntries: ['/login?returnTo=%2Fdashboard'],
      session: null,
    });
    await user.click(await screen.findByText('开发账号登录'));
    await user.click(await screen.findByRole('button', { name: '登录' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/dashboard'));
    expect(tokenStore.accessToken).not.toBeNull();
    expect(tokenStore.hasRefreshToken()).toBe(true);
  });

  it('非法 returnTo 回退到审核工作台，防开放重定向', async () => {
    const user = userEvent.setup();
    const { router } = renderApp({
      initialEntries: ['/login?returnTo=%2F%2Fevil.example.com'],
      session: null,
    });
    await user.click(await screen.findByText('开发账号登录'));
    await user.click(await screen.findByRole('button', { name: '登录' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/review'));
  });

  it('过期 refresh token 回退到 Cookie 会话而非强制登出', async () => {
    tokenStore.saveRefreshToken('rotated-elsewhere');
    server.use(
      http.post('*/api/v1/auth/refresh', () =>
        HttpResponse.json(
          {
            success: false,
            data: null,
            error: { code: 'TOKEN_INVALID', message: 'expired' },
            meta: null,
          },
          { status: 401 },
        ),
      ),
      http.get('*/api/v1/auth/me', () =>
        HttpResponse.json({
          success: true,
          data: {
            uid: 'u-employee',
            tenant_id: 't-employee',
            role: 'employee',
            display_name: '员工小王',
            scopes: [],
          },
          error: null,
          meta: null,
        }),
      ),
    );
    render(
      <AuthProvider>
        <BootstrapProbe />
      </AuthProvider>,
    );
    expect(await screen.findByText('员工小王')).toBeInTheDocument();
  });

  it('反斜杠 returnTo 视为外部地址并回退（防开放重定向）', async () => {
    const user = userEvent.setup();
    const { router } = renderApp({
      initialEntries: ['/login?returnTo=%2F%5Cevil.example.com'],
      session: null,
    });
    await user.click(await screen.findByText('开发账号登录'));
    await user.click(await screen.findByRole('button', { name: '登录' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/review'));
  });

  it('登录失败展示错误且不写令牌', async () => {
    const user = userEvent.setup();
    renderApp({ initialEntries: ['/login'], session: null });
    await user.click(await screen.findByText('开发账号登录'));
    const input = await screen.findByLabelText('用户名');
    await user.clear(input);
    await user.type(input, 'locked');
    await user.click(screen.getByRole('button', { name: '登录' }));
    expect(await screen.findByText('用户名或密码错误')).toBeInTheDocument();
    expect(tokenStore.accessToken).toBeNull();
  });

  it('AuthContext 暴露角色判断与会话用户', async () => {
    renderWithProviders(<SessionProbe />, { session: platformAdminSession });
    expect(screen.getByText('平台管理员')).toBeInTheDocument();
    expect(screen.getByText('是管理员')).toBeInTheDocument();
  });

  it('登出清理令牌存储', () => {
    renderApp({ initialEntries: ['/tasks'], session: employeeSession });
    expect(tokenStore.accessToken).not.toBeNull();
    tokenStore.clear();
    expect(tokenStore.accessToken).toBeNull();
    expect(tokenStore.hasRefreshToken()).toBe(false);
  });
});