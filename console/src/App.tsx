import { useEffect, useState } from 'react';
import { App as AntdApp, ConfigProvider } from 'antd';
import enUS from 'antd/locale/en_US';
import zhCN from 'antd/locale/zh_CN';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { RouterProvider } from 'react-router-dom';
import { AuthProvider } from './auth/AuthContext';
import { t, useLocale } from './i18n';
import { ErrorBoundary } from './components/common/ErrorBoundary';
import { NotifyBridge } from './components/common/NotifyBridge';
import { createAppRouter } from './router';
import { appTheme } from './styles/theme';
import './styles/console.css';

export default function App() {
  const locale = useLocale();
  const [queryClient] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            retry: 2,
            refetchOnWindowFocus: false,
          },
        },
      }),
  );
  const [router] = useState(() => createAppRouter());

  useEffect(() => {
    document.title = t('app.name');
    document.documentElement.lang = locale;
  }, [locale]);

  return (
    <ConfigProvider
      locale={locale === 'en-US' ? enUS : zhCN}
      button={{ autoInsertSpace: false }}
      theme={appTheme}
    >
      <AntdApp>
        <NotifyBridge />
        <ErrorBoundary>
          <QueryClientProvider client={queryClient}>
            <AuthProvider>
              <RouterProvider key={locale} router={router} />
            </AuthProvider>
          </QueryClientProvider>
        </ErrorBoundary>
      </AntdApp>
    </ConfigProvider>
  );
}
