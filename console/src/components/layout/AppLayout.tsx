import { useState } from 'react';
import { Layout, theme } from 'antd';
import { Outlet, useNavigate } from 'react-router-dom';
import { useAuth } from '../../auth/useAuth';
import { t, useLocale } from '../../i18n';
import { ErrorBoundary } from '../common/ErrorBoundary';
import { SideNav } from './SideNav';
import { TopBar } from './TopBar';

export function AppLayout() {
  const [collapsed, setCollapsed] = useState(false);
  useLocale();
  const { user, logout } = useAuth();
  const navigate = useNavigate();
  const { token } = theme.useToken();

  const handleLogout = (): void => {
    void logout().finally(() => navigate('/login', { replace: true }));
  };

  return (
    <Layout className="app-shell">
      <a className="skip-link" href="#main-content">
        {t('app.skipToContent')}
      </a>
      <SideNav collapsed={collapsed} onCollapse={setCollapsed} />
      <Layout>
        {user ? <TopBar user={user} onLogout={handleLogout} /> : null}
        <Layout.Content
          id="main-content"
          className="app-content"
          tabIndex={-1}
          style={{ background: token.colorBgLayout }}
        >
          <main className="app-main">
            <ErrorBoundary>
              <Outlet />
            </ErrorBoundary>
          </main>
        </Layout.Content>
      </Layout>
    </Layout>
  );
}
