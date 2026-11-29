import { Component, type ErrorInfo, type ReactNode } from 'react';
import { Button, Result } from 'antd';
import { t } from '../../i18n';

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  hasError: boolean;
  requestId: string;
}

/**
 * 类组件是 React 错误边界限制所需；捕获渲染异常后展示请求 ID 与重试。
 * 上报适配点：接入 web-vitals/Sentry 时在 componentDidCatch 中上送。
 */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false, requestId: '' };

  static getDerivedStateFromError(): Partial<ErrorBoundaryState> {
    return { hasError: true };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    const requestId =
      (error as Error & { requestId?: string }).requestId ??
      `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    this.setState({ requestId });
    // 生产接入点：Sentry.captureException(error, { extra: { componentStack: info.componentStack, requestId } })
    void info;
  }

  private handleReset = (): void => {
    this.setState({ hasError: false, requestId: '' });
  };

  render(): ReactNode {
    if (!this.state.hasError) return this.props.children;
    return (
      <Result
        status="error"
        title={t('error.title')}
        subTitle={t('error.description')}
        extra={[
          <Button key="reset" type="primary" onClick={this.handleReset}>
            {t('error.reset')}
          </Button>,
          <span key="rid" style={{ color: 'rgba(0,0,0,0.45)', fontSize: 12 }}>
            {t('error.requestId', { id: this.state.requestId })}
          </span>,
        ]}
      />
    );
  }
}