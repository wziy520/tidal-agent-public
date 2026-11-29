import { useQuery } from '@tanstack/react-query';
import { Alert, Button, Card, Space, Spin, Typography } from 'antd';
import { fetchOpenApiSpec } from '../api/openapi';
import { queryKeys } from '../api/queryKeys';
import { QuickStart } from '../components/apiDocs/QuickStart';
import { SwaggerViewer } from '../components/apiDocs/SwaggerViewer';
import { shouldRetry } from '../hooks/queryPolicy';
import { t } from '../i18n';

export default function ApiDocsPage() {
  const specQuery = useQuery({
    queryKey: queryKeys.apiDocs.spec,
    queryFn: fetchOpenApiSpec,
    staleTime: 5 * 60_000,
    retry: shouldRetry,
  });

  return (
    <div>
      <Space direction="vertical" size={4} style={{ marginBottom: 16 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          {t('apiDocs.title')}
        </Typography.Title>
        <Typography.Text type="secondary">{t('apiDocs.subtitle')}</Typography.Text>
      </Space>

      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        <Card title={t('apiDocs.quickStart')} size="small">
          <QuickStart />
        </Card>

        <Card
          title={t('apiDocs.swaggerTitle')}
          size="small"
          extra={
            specQuery.data ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {t('apiDocs.endpointCount', { n: Object.keys(specQuery.data.paths).length })}
              </Typography.Text>
            ) : null
          }
        >
          <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>
            {t('apiDocs.specHint')}
          </Typography.Paragraph>
          {specQuery.isLoading ? (
            <Space>
              <Spin size="small" />
              <Typography.Text type="secondary">{t('common.loading')}</Typography.Text>
            </Space>
          ) : null}
          {specQuery.isError ? (
            <Alert
              type="error"
              showIcon
              message={t('apiDocs.specLoadError')}
              description={specQuery.error instanceof Error ? specQuery.error.message : undefined}
              action={
                <Button size="small" onClick={() => void specQuery.refetch()}>
                  {t('common.retry')}
                </Button>
              }
            />
          ) : null}
          {specQuery.data ? <SwaggerViewer spec={specQuery.data} /> : null}
        </Card>
      </Space>
    </div>
  );
}