import { useState } from 'react';
import { Alert, Button } from 'antd';
import { AuditTable } from '../components/admin/AuditTable';
import { useAudit } from '../hooks/useAdmin';
import { t } from '../i18n';

export default function AuditPage() {
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const auditQuery = useAudit(page, pageSize);

  return (
    <div>
      {auditQuery.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('notify.requestFailed')}
          action={
            <Button size="small" onClick={() => void auditQuery.refetch()}>
              {t('common.retry')}
            </Button>
          }
          style={{ marginBottom: 12 }}
        />
      ) : null}
      <AuditTable
        entries={auditQuery.data?.items ?? []}
        total={auditQuery.data?.meta.total ?? 0}
        page={page}
        pageSize={pageSize}
        onPageChange={(nextPage, nextSize) => {
          setPage(nextPage);
          setPageSize(nextSize);
        }}
      />
    </div>
  );
}