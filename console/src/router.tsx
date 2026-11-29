import { lazy, Suspense, type ReactNode } from 'react';
import { Navigate, createBrowserRouter, type RouteObject } from 'react-router-dom';
import { RequireAuth, RequireRole } from './auth/RequireRole';
import { AppLayout } from './components/layout/AppLayout';
import { PageSkeleton } from './components/common/PageSkeleton';
import LoginPage from './pages/LoginPage';
import NotFoundPage from './pages/NotFoundPage';
const AdminIndexRedirect = lazy(() => import('./pages/AdminIndexRedirect'));

const ReviewWorkbench = lazy(() => import('./pages/ReviewWorkbench'));
const SubscriptionsPage = lazy(() => import('./pages/SubscriptionsPage'));
const ShowbackPage = lazy(() => import('./pages/ShowbackPage'));
const TasksPage = lazy(() => import('./pages/TasksPage'));
const TaskNewPage = lazy(() => import('./pages/TaskNewPage'));
const TaskDetailPage = lazy(() => import('./pages/TaskDetailPage'));
const DashboardPage = lazy(() => import('./pages/DashboardPage'));
const UsagePage = lazy(() => import('./pages/UsagePage'));
const CredentialsPage = lazy(() => import('./pages/CredentialsPage'));
const McpPage = lazy(() => import('./pages/McpPage'));
const ApiKeysPage = lazy(() => import('./pages/ApiKeysPage'));
const ApiDocsPage = lazy(() => import('./pages/ApiDocsPage'));
const NotificationsPage = lazy(() => import('./pages/NotificationsPage'));
const SettlementsPage = lazy(() => import('./pages/SettlementsPage'));
const AdminPage = lazy(() => import('./pages/AdminPage'));
const TenantAdminPage = lazy(() => import('./pages/TenantAdminPage'));
const AuditPage = lazy(() => import('./pages/AuditPage'));
const SchedulingPage = lazy(() => import('./pages/SchedulingPage'));
const IsolationAuditPage = lazy(() => import('./pages/IsolationAuditPage'));

function suspended(node: ReactNode): ReactNode {
  return <Suspense fallback={<PageSkeleton />}>{node}</Suspense>;
}

export const appRoutes: RouteObject[] = [
  { path: '/login', element: <LoginPage /> },
  {
    element: (
      <RequireAuth>
        <AppLayout />
      </RequireAuth>
    ),
    children: [
      { index: true, element: <Navigate to="/review" replace /> },
      { path: 'review', element: suspended(<ReviewWorkbench />) },
      {
        path: 'showback',
        element: (
          <RequireRole roles={['tenant-admin', 'platform-admin', 'auditor']}>
            {suspended(<ShowbackPage />)}
          </RequireRole>
        ),
      },
      { path: 'subscriptions', element: suspended(<SubscriptionsPage />) },
          { path: 'tasks', element: suspended(<TasksPage />) },
      { path: 'tasks/new', element: suspended(<TaskNewPage />) },
      { path: 'tasks/:id', element: suspended(<TaskDetailPage />) },
      { path: 'dashboard', element: suspended(<DashboardPage />) },
      { path: 'usage', element: suspended(<UsagePage />) },
      { path: 'credentials', element: suspended(<CredentialsPage />) },
      { path: 'mcp', element: suspended(<McpPage />) },
      { path: 'settings/api-keys', element: suspended(<ApiKeysPage />) },
      { path: 'api-docs', element: suspended(<ApiDocsPage />) },
      { path: 'notifications', element: suspended(<NotificationsPage />) },
      {
        path: 'settlements',
        element: (
          <RequireRole roles={['tenant-admin', 'platform-admin']}>
            {suspended(<SettlementsPage />)}
          </RequireRole>
        ),
      },
      {
        path: 'admin',
        element: (
          <RequireRole roles={['tenant-admin', 'platform-admin', 'auditor']}>
            {suspended(<AdminPage />)}
          </RequireRole>
        ),
        children: [
          { index: true, element: suspended(<AdminIndexRedirect />) },
          {
            path: 'tenants',
            element: (
              <RequireRole roles={['tenant-admin', 'platform-admin']}>
                {suspended(<TenantAdminPage />)}
              </RequireRole>
            ),
          },
          {
            path: 'audit',
            element: (
              <RequireRole roles={['platform-admin', 'auditor']}>
                {suspended(<AuditPage />)}
              </RequireRole>
            ),
          },
          {
            path: 'scheduling',
            element: (
              <RequireRole roles={['platform-admin']}>
                {suspended(<SchedulingPage />)}
              </RequireRole>
            ),
          },
          {
            path: 'isolation',
            element: (
              <RequireRole roles={['platform-admin', 'auditor']}>
                {suspended(<IsolationAuditPage />)}
              </RequireRole>
            ),
          },
        ],
      },
    ],
  },
  { path: '*', element: <NotFoundPage /> },
];

export function createAppRouter() {
  return createBrowserRouter(appRoutes);
}