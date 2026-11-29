import { useCallback, useMemo } from 'react';
import { Alert, App, Button } from 'antd';
import { PlusOutlined } from '@ant-design/icons';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { TASK_STATES, TASK_TYPES, type Task, type TaskState, type TaskType } from '../api/types';
import { useCancelTask, useTasks } from '../hooks/useTasks';
import { t } from '../i18n';
import { EmptyState } from '../components/common/EmptyState';
import { PageHeader } from '../components/common/PageHeader';
import { TaskFilters, type TaskFiltersValue } from '../components/tasks/TaskFilters';
import { TaskTable } from '../components/tasks/TaskTable';
import { notify } from '../utils/notify';

const PAGE_SIZES = [10, 20, 50];

function parseFilters(params: URLSearchParams): TaskFiltersValue {
  const rawState = params.get('state');
  const rawType = params.get('task_type');
  const rawQ = params.get('q');
  return {
    state: rawState && (TASK_STATES as readonly string[]).includes(rawState) ? (rawState as TaskState) : undefined,
    task_type: rawType && (TASK_TYPES as readonly string[]).includes(rawType) ? (rawType as TaskType) : undefined,
    q: rawQ && rawQ.trim().length > 0 ? rawQ : undefined,
  };
}

function parsePage(params: URLSearchParams): number {
  const raw = Number(params.get('page') ?? 1);
  return Number.isFinite(raw) && raw >= 1 ? Math.floor(raw) : 1;
}

function parsePageSize(params: URLSearchParams): number {
  const raw = Number(params.get('pageSize') ?? 20);
  return PAGE_SIZES.includes(raw) ? raw : 20;
}

export default function TasksPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const { modal } = App.useApp();
  const filters = useMemo(() => parseFilters(searchParams), [searchParams]);
  const page = parsePage(searchParams);
  const pageSize = parsePageSize(searchParams);
  const query = useTasks({ ...filters, page, pageSize });
  const cancelMutation = useCancelTask();

  const hasFilters = Boolean(filters.state || filters.task_type || filters.q);

  const apply = useCallback(
    (next: { filters?: TaskFiltersValue; page?: number; pageSize?: number }) => {
      const params = new URLSearchParams(searchParams);
      const nextFilters = next.filters ?? filters;
      const setOrDelete = (key: string, value: string | undefined): void => {
        if (value) params.set(key, value);
        else params.delete(key);
      };
      setOrDelete('state', nextFilters.state);
      setOrDelete('task_type', nextFilters.task_type);
      setOrDelete('q', nextFilters.q);
      params.set('page', String(next.page ?? (next.filters ? 1 : page)));
      params.set('pageSize', String(next.pageSize ?? pageSize));
      setSearchParams(params, { replace: true });
    },
    [filters, page, pageSize, searchParams, setSearchParams],
  );

  const handleCancel = (task: Task): void => {
    modal.confirm({
      title: t('task.list.cancelTitle'),
      content: t('task.list.cancelDescription'),
      okText: t('common.confirm'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await cancelMutation.mutateAsync(task.id);
          notify.success(t('task.list.cancelSuccess'));
        } catch {
          notify.error(t('task.list.cancelFailed'));
        }
      },
    });
  };

  const data = query.data;
  const tasks = data?.items ?? [];

  return (
    <div>
      <PageHeader
        title={t('task.list.title')}
        subtitle={t('task.list.subtitle')}
        actions={
          <Button type="primary" icon={<PlusOutlined />} onClick={() => navigate('/tasks/new')}>
            {t('task.list.new')}
          </Button>
        }
      />

      <div className="page-section">
        <TaskFilters
          value={filters}
          onChange={(next) => apply({ filters: next })}
          disabled={query.isLoading}
        />
      </div>

      {query.isError ? (
        <Alert
          type="error"
          showIcon
          message={t('task.list.loadError')}
          style={{ marginBottom: 16 }}
          action={
            <Button size="small" onClick={() => void query.refetch()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : null}

      {!query.isLoading && tasks.length === 0 ? (
        <EmptyState
          title={t('task.list.empty')}
          description={t('task.list.emptyDescription')}
          action={
            hasFilters ? (
              <Button onClick={() => apply({ filters: {}, page: 1 })}>{t('task.list.clearFilters')}</Button>
            ) : (
              <Button type="primary" onClick={() => navigate('/tasks/new')}>
                {t('task.list.new')}
              </Button>
            )
          }
        />
      ) : (
        <TaskTable
          tasks={tasks}
          loading={query.isLoading}
          meta={data?.meta ?? null}
          page={page}
          pageSize={pageSize}
          onPageChange={(nextPage, nextPageSize) => apply({ page: nextPage, pageSize: nextPageSize })}
          onRowClick={(task) => navigate(`/tasks/${encodeURIComponent(task.id)}`)}
          onCancel={handleCancel}
        />
      )}
    </div>
  );
}