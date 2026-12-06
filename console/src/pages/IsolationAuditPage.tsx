import { useState } from 'react';
import { Alert, Button, Input, Select, Space, Typography } from 'antd';
import { SearchOutlined } from '@ant-design/icons';
import { ISOLATION_RESULT_META, type IsolationAuditResult } from '../api/types';
import { IsolationAuditTable } from '../components/scheduling/IsolationAuditTable';
import type {
  IsolationResultFilter,
  IsolationVerifiedFilter,
} from '../api/distributions';
import { useIsolationAudit } from '../hooks/useScheduling';
import { localizedMeta, t } from '../i18n';

const RESULT_OPTIONS: Array<{ value: IsolationResultFilter; label: string }> = localizedMeta([
  { value: 'all', label: 'isolation.allResults' },
  ...(Object.keys(ISOLATION_RESULT_META) as IsolationAuditResult[]).map((result) => ({
    value: result,
    label: ISOLATION_RESULT_META[result].label,
  })),
]);

const VERIFIED_OPTIONS: Array<{ value: IsolationVerifiedFilter; label: string }> = localizedMeta([
  { value: 'all', label: 'isolation.allVerified' },
  { value: 'true', label: 'isolation.verifiedOnly' },
  { value: 'false', label: 'isolation.failedOnly' },
]);

export default function IsolationAuditPage() {
  const [ownerInput, setOwnerInput] = useState('');
  const [ownerFilter, setOwnerFilter] = useState('');
  const [result, setResult] = useState<IsolationResultFilter>('all');
  const [verified, setVerified] = useState<IsolationVerifiedFilter>('all');
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);

  const query = useIsolationAudit(
    { owner_uid: ownerFilter, result, owner_bind_verified: verified },
    page,
    pageSize,
  );
  const entries = query.data?.items ?? [];
  const violations = entries.filter((entry) => !entry.owner_bind_verified).length;

  const resetPage = (): void => setPage(1);

  return (
    <div>
      <Space direction="vertical" size={4} style={{ marginBottom: 12 }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          {t('isolation.title')}
        </Typography.Title>
        <Typography.Text type="secondary">{t('isolation.subtitle')}</Typography.Text>
      </Space>

      <Space wrap size={[8, 8]} style={{ marginBottom: 12 }}>
        <Input.Search
          aria-label={t('isolation.filterOwner')}
          value={ownerInput}
          placeholder={t('isolation.filterOwner')}
          allowClear
          enterButton={<SearchOutlined />}
          onChange={(event) => {
            setOwnerInput(event.target.value);
            if (event.target.value === '') {
              setOwnerFilter('');
              resetPage();
            }
          }}
          onSearch={(value) => {
            setOwnerFilter(value.trim());
            resetPage();
          }}
          style={{ width: 220 }}
        />
        <Select
          aria-label={t('isolation.filterResult')}
          value={result}
          options={RESULT_OPTIONS}
          onChange={(value) => {
            setResult(value);
            resetPage();
          }}
          style={{ width: 160 }}
        />
        <Select
          aria-label={t('isolation.filterVerified')}
          value={verified}
          options={VERIFIED_OPTIONS}
          onChange={(value) => {
            setVerified(value);
            resetPage();
          }}
          style={{ width: 180 }}
        />
        <Button
          onClick={() => {
            setOwnerInput('');
            setOwnerFilter('');
            setResult('all');
            setVerified('all');
            resetPage();
          }}
        >
          {t('common.reset')}
        </Button>
      </Space>

      {violations > 0 ? (
        <Alert
          type="error"
          showIcon
          data-testid="isolation-violation-alert"
          message={t('isolation.violationAlert', { n: violations })}
          style={{ marginBottom: 12 }}
        />
      ) : null}

      {query.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('isolation.loadError')}
          action={
            <Button size="small" onClick={() => void query.refetch()}>
              {t('common.retry')}
            </Button>
          }
          style={{ marginBottom: 12 }}
        />
      ) : null}

      <IsolationAuditTable
        entries={entries}
        total={query.data?.meta.total ?? 0}
        page={page}
        pageSize={pageSize}
        loading={query.isLoading}
        onPageChange={(nextPage, nextSize) => {
          setPage(nextPage);
          setPageSize(nextSize);
        }}
      />
    </div>
  );
}