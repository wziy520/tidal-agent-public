import { useMemo } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Typography } from 'antd';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { queryKeys } from '../api/queryKeys';
import * as tasksApi from '../api/tasks';
import type { Task, TaskCreate, TaskType } from '../api/types';
import { TASK_TYPES } from '../api/types';
import { PageSkeleton } from '../components/common/PageSkeleton';
import { FALLBACK_TEMPLATES } from '../components/form/fallbackTemplates';
import { TaskWizard } from '../components/form/TaskWizard';
import { useTemplates } from '../hooks/useTemplates';
import { t } from '../i18n';
import { notify } from '../utils/notify';

interface CreateVariables {
  payload: TaskCreate;
  idempotencyKey: string;
}

export default function TaskNewPage() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const rawType = searchParams.get('type');
  const initialTaskType =
    rawType && (TASK_TYPES as readonly string[]).includes(rawType) ? (rawType as TaskType) : undefined;
  const templatesQuery = useTemplates();

  const templates = useMemo(() => {
    const loaded = templatesQuery.data ?? [];
    if (loaded.length === 0) return [...FALLBACK_TEMPLATES];
    // Backend templates are authoritative; only fill task types the API did
    // not return (offline/degraded) so the wizard never shows duplicates.
    const covered = new Set(loaded.map((template) => template.task_type));
    return [...loaded, ...FALLBACK_TEMPLATES.filter((tpl) => !covered.has(tpl.task_type))];
  }, [templatesQuery.data]);

  const mutation = useMutation<Task, unknown, CreateVariables>({
    mutationFn: ({ payload, idempotencyKey }) => tasksApi.create(payload, idempotencyKey),
    onSuccess: (task) => {
      queryClient.setQueryData(queryKeys.tasks.detail(task.id), task);
      void queryClient.invalidateQueries({ queryKey: queryKeys.tasks.all });
    },
  });

  const handleSubmit = async (payload: TaskCreate, idempotencyKey: string): Promise<Task> => {
    const task = await mutation.mutateAsync({ payload, idempotencyKey });
    notify.success(t('wizard.submitSuccess'));
    navigate(`/tasks/${encodeURIComponent(task.id)}`);
    return task;
  };

  if (templatesQuery.isLoading && templates.length === FALLBACK_TEMPLATES.length) {
    return <PageSkeleton />;
  }

  return (
    <div>
      <Typography.Title level={3} style={{ marginBottom: 4 }}>
        {t('wizard.title')}
      </Typography.Title>
      <Typography.Paragraph type="secondary">{t('wizard.subtitle')}</Typography.Paragraph>
      <TaskWizard
        templates={templates}
        initialTaskType={initialTaskType}
        submitting={mutation.isPending}
        onSubmit={handleSubmit}
      />
    </div>
  );
}