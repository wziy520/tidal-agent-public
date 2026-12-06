import { useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  Segmented,
  Select,
  Space,
  Steps,
  Tag,
  Typography,
  type FormInstance,
} from 'antd';
import type { NamePath } from 'antd/es/form/interface';
import { ApiError } from '../../api/client';
import type {
  ClearanceLevel,
  Task,
  TaskCreate,
  TaskType,
  Template,
  WorkflowCatalogEntry,
} from '../../api/types';
import * as workflowsApi from '../../api/workflows';
import { useIdempotencyKey } from '../../hooks/useIdempotencyKey';
import { localizedMeta, t } from '../../i18n';
import { defaultDeadlineFrom } from '../../utils/datetime';
import { buildDistributionTarget, distributionFieldNames } from './distributionTarget';
import { buildMcpToolCalls } from './mcpToolCalls';
import { StepDistribution } from './StepDistribution';
import { StepMcpTools } from './StepMcpTools';
import { StepParams } from './StepParams';
import { StepSchedule } from './StepSchedule';
import { StepTaskType } from './StepTaskType';
import { StepTemplate } from './StepTemplate';
import { WIZARD_STEP_COUNT, type WizardFormValues } from './wizardTypes';
import dayjs from 'dayjs';

export interface TaskWizardProps {
  templates: Template[];
  initialTaskType?: TaskType;
  submitting: boolean;
  onSubmit: (payload: TaskCreate, idempotencyKey: string) => Promise<Task>;
}

interface ValidateErrorInfo {
  errorFields?: { name: NamePath; errors: string[] }[];
}

type SubmitMode = 'template' | 'workflow';
const CLEARANCE_OPTIONS: { value: ClearanceLevel; label: string }[] = localizedMeta([
  { value: 'L1', label: 'wizard.clearance.L1' },
  { value: 'L2', label: 'wizard.clearance.L2' },
  { value: 'L3', label: 'wizard.clearance.L3' },
  { value: 'L4', label: 'wizard.clearance.L4' },
]);

function workflowToTemplate(entry: WorkflowCatalogEntry): Template {
  const sensitivity: Template['sensitivity'] =
    entry.clearance === 'L3' || entry.clearance === 'L4'
      ? 'confidential'
      : entry.clearance === 'L1'
        ? 'public'
        : 'internal';
  return {
    id: `workflow:${entry.id}`,
    name: `${entry.id} · ${entry.title}`,
    task_type: entry.task_type,
    version: `v${entry.version}`,
    group: 'platform',
    description: t('wizard.workflowSummary', { n: entry.step_count, clearance: entry.clearance }),
    roles: [],
    zero_code: false,
    params_schema: entry.params_schema,
    default_params: {},
    example_params: entry.example_params,
    artifacts: [],
    est_duration_s: 1800,
    sensitivity,
  };
}

function workflowOptions(entries: WorkflowCatalogEntry[], taskType?: TaskType) {
  return entries
    .filter((entry) => !taskType || entry.task_type === taskType)
    .map((entry) => ({
      value: entry.id,
      label: `${entry.id} · ${entry.title}（${entry.clearance}）`,
    }));
}

function focusFirstError(form: FormInstance<WizardFormValues>, error: unknown): void {
  if (!error || typeof error !== 'object' || !('errorFields' in error)) return;
  const info = error as ValidateErrorInfo;
  const first = info.errorFields?.[0];
  if (first) form.scrollToField(first.name, { block: 'center' });
}

function extractTaskId(details: unknown): string | null {
  const first = Array.isArray(details) ? details[0] : details;
  if (!first || typeof first !== 'object' || !('task_id' in first)) return null;
  const taskId = (first as { task_id?: unknown }).task_id;
  return typeof taskId === 'string' ? taskId : null;
}

interface TemplatePickerProps {
  value?: string;
  onChange?: (value: string) => void;
  onPicked?: (template: Template) => void;
  templates: Template[];
  taskType?: TaskType;
}

function TemplatePicker({ value, onChange, onPicked, templates, taskType }: TemplatePickerProps) {
  if (!taskType) {
    return <Typography.Text type="secondary">{t('wizard.typeRequired')}</Typography.Text>;
  }
  return (
    <StepTemplate
      templates={templates}
      taskType={taskType}
      value={value}
      onChange={(template) => {
        onPicked?.(template);
        onChange?.(template.id);
      }}
    />
  );
}

export function TaskWizard({ templates, initialTaskType, submitting, onSubmit }: TaskWizardProps) {
  const [form] = Form.useForm<WizardFormValues>();
  const [current, setCurrent] = useState(0);
  const [localSubmitting, setLocalSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [conflictTaskId, setConflictTaskId] = useState<string | null>(null);
  const [selectedTemplate, setSelectedTemplate] = useState<Template | null>(null);
  const [submitMode, setSubmitMode] = useState<SubmitMode>('template');
  const [workflows, setWorkflows] = useState<WorkflowCatalogEntry[]>([]);
  const [workflowLoading, setWorkflowLoading] = useState(false);
  const [selectedWorkflow, setSelectedWorkflow] = useState<WorkflowCatalogEntry | null>(
    null,
  );
  const { idempotencyKey, rotate } = useIdempotencyKey();
  const headingRef = useRef<HTMLDivElement>(null);

  const taskType = form.getFieldValue('task_type') as TaskType | undefined;

  const handleTemplatePicked = (template: Template): void => {
    setSelectedTemplate(template);
    setSelectedWorkflow(null);
    form.setFieldValue('task_type', template.task_type);
    form.setFieldValue('template_id', template.id);
    form.setFieldValue('workflow_id', undefined);
    form.setFieldValue('params', { ...template.default_params });
  };

  const handleWorkflowPicked = (workflowId: string): void => {
    const entry = workflows.find((item) => item.id === workflowId) ?? null;
    if (!entry) return;
    setSelectedWorkflow(entry);
    setSelectedTemplate(workflowToTemplate(entry));
    form.setFieldValue('task_type', entry.task_type);
    form.setFieldValue('template_id', undefined);
    form.setFieldValue('workflow_id', entry.id);
    form.setFieldValue('params', {});
  };

  const switchMode = (mode: SubmitMode): void => {
    setSubmitMode(mode);
    setSelectedWorkflow(null);
    setSelectedTemplate(null);
    form.setFieldValue('template_id', undefined);
    form.setFieldValue('workflow_id', undefined);
    form.setFieldValue('params', {});
  };

  useEffect(() => {
    headingRef.current?.focus();
  }, [current]);

  const workflowRequested = useRef(false);

  useEffect(() => {
    if (submitMode !== 'workflow' || workflowRequested.current) return;
    workflowRequested.current = true;
    setWorkflowLoading(true);
    void workflowsApi
      .list()
      .then((entries) => setWorkflows(entries))
      .finally(() => setWorkflowLoading(false));
  }, [submitMode]);

  const busy = submitting || localSubmitting;

  const validate = async (names: NamePath[]): Promise<boolean> => {
    try {
      await form.validateFields(names);
      setSubmitError(null);
      return true;
    } catch (error) {
      focusFirstError(form, error);
      return false;
    }
  };

  const paramNames = useMemo<NamePath[]>(() => {
    if (!selectedTemplate) return [];
    return Object.keys(selectedTemplate.params_schema.properties).map((key) => ['params', key]);
  }, [selectedTemplate]);

  const goNext = async (): Promise<void> => {
    if (current === 0) {
      const chosenType = form.getFieldValue('task_type') as TaskType | undefined;
      if (selectedTemplate && chosenType && selectedTemplate.task_type !== chosenType) {
        setSelectedTemplate(null);
        setSelectedWorkflow(null);
        form.setFieldValue('template_id', undefined);
        form.setFieldValue('workflow_id', undefined);
        form.setFieldValue('params', {});
      }
      if (await validate(['title', 'task_type'])) {
        setCurrent((step) => Math.min(WIZARD_STEP_COUNT - 1, step + 1));
      }
      return;
    }
    if (current === 1 && submitMode === 'workflow') {
      if (!selectedWorkflow) {
        setSubmitError(t('wizard.workflowRequired'));
        return;
      }
      setSubmitError(null);
      setCurrent((step) => Math.min(WIZARD_STEP_COUNT - 1, step + 1));
      return;
    }
    if (await validate(['template_id'])) {
      setCurrent((step) => Math.min(WIZARD_STEP_COUNT - 1, step + 1));
    }
  };

  const handleParamsNext = async (): Promise<void> => {
    if (await validate(paramNames)) setCurrent(3);
  };

  const handleDistributionNext = async (): Promise<void> => {
    const kind = form.getFieldValue('distribution_kind') as WizardFormValues['distribution_kind'];
    if (await validate(distributionFieldNames(kind))) setCurrent(4);
  };

  const handleMcpNext = (): void => {
    setCurrent(5);
  };

  const handleSubmit = async (): Promise<void> => {
    setConflictTaskId(null);
    setSubmitError(null);
    if (!(await validate(['deadline', 'priority']))) return;
    const values = form.getFieldsValue(true);
    if (!values.task_type || (!values.template_id && !values.workflow_id) || !values.title) {
      setCurrent(0);
      return;
    }
    const params: Record<string, unknown> = { ...(values.params ?? {}) };
    const target = buildDistributionTarget(values);
    if (target) params.distribution = [target];
    else delete params.distribution;
    const mcpTools = buildMcpToolCalls(values.mcp_tools);
    if (mcpTools === null) {
      setSubmitError(t('wizard.mcpArgsInvalid'));
      return;
    }
    if (mcpTools.length > 0) params.mcp_tools = mcpTools;
    else delete params.mcp_tools;
    if (values.context_refs && values.context_refs.length > 0) {
      params.context_refs = [...values.context_refs];
    } else {
      delete params.context_refs;
    }
    const payload: TaskCreate = {
      task_type: values.task_type,
      title: values.title,
      params,
      priority: values.priority ?? 50,
      deadline: values.deadline ? dayjs(values.deadline).toISOString() : null,
    };
    if (values.workflow_id) payload.workflow_id = values.workflow_id;
    else if (values.template_id) payload.template_id = values.template_id;
    if (values.data_level) payload.data_level = values.data_level;
    const reviewer = (values.reviewer_uid ?? '').trim();
    if (reviewer) payload.reviewer_uid = reviewer;
    setLocalSubmitting(true);
    try {
      await onSubmit(payload, idempotencyKey);
      rotate();
    } catch (error) {
      if (
        error instanceof ApiError &&
        (error.code === 'IDEMPOTENCY_CONFLICT' || error.code === 'CONFLICT')
      ) {
        setConflictTaskId(extractTaskId(error.details) ?? '');
      } else if (error instanceof ApiError && error.status === 429) {
        setSubmitError(t('wizard.quotaDescription'));
      } else if (error instanceof ApiError) {
        setSubmitError(error.message);
      } else {
        setSubmitError(t('wizard.submitFailed'));
      }
    } finally {
      setLocalSubmitting(false);
    }
  };

  const steps = [
    t('wizard.step.type'),
    t('wizard.step.template'),
    t('wizard.step.params'),
    t('wizard.step.distribution'),
    t('wizard.step.mcp'),
    t('wizard.step.schedule'),
  ];

  return (
    <Form<WizardFormValues>
      form={form}
      layout="vertical"
      initialValues={{
        title: '',
        task_type: initialTaskType,
        priority: 50,
        deadline: dayjs(defaultDeadlineFrom()),
        params: {},
        workflow_id: undefined,
        data_level: undefined,
        reviewer_uid: '',
        distribution_create_mr: true,
        distribution_branch: 'main',
        mcp_tools: [],
        mcp_draft_args: '{}',
        context_refs: [],
      }}
      scrollToFirstError={{ block: 'center' }}
    >
      <Card>
        <div ref={headingRef} tabIndex={-1} aria-live="polite">
          <Typography.Text type="secondary">{t('wizard.step', { current: current + 1, total: WIZARD_STEP_COUNT })}</Typography.Text>
          <Steps
            current={current}
            items={steps.map((title) => ({ title }))}
            style={{ marginTop: 8, marginBottom: 24 }}
            size="small"
          />
        </div>

        {conflictTaskId !== null ? (
          <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 16 }}
            message={t('wizard.duplicate')}
            description={t('wizard.duplicateDescription')}
            action={
              conflictTaskId ? (
                <Button size="small" href={`/tasks/${encodeURIComponent(conflictTaskId)}`}>
                  {t('wizard.viewExisting')}
                </Button>
              ) : undefined
            }
          />
        ) : null}
        {submitError ? (
          <Alert type="error" showIcon style={{ marginBottom: 16 }} message={submitError} />
        ) : null}

        <div style={{ marginTop: current === 0 ? 0 : 8 }}>
          {current === 0 ? (
            <>
              <Form.Item
                name="title"
                label={t('wizard.titleLabel')}
                rules={[
                  { required: true, message: t('wizard.titleRequired') },
                  { min: 1, max: 200, message: t('wizard.titleLength') },
                ]}
              >
                <Input
                  placeholder={t('wizard.titlePlaceholder')}
                  maxLength={200}
                  showCount
                  aria-required="true"
                />
              </Form.Item>
              <Form.Item
                name="task_type"
                label={t('wizard.step.type')}
                rules={[{ required: true, message: t('wizard.typeRequired') }]}
              >
                <StepTaskType />
              </Form.Item>
            </>
          ) : null}

          {current === 1 ? (
            <div>
              <Segmented<SubmitMode>
                value={submitMode}
                onChange={(mode) => switchMode(mode)}
                options={[
                  { value: 'template', label: t('wizard.sourceTemplate') },
                  { value: 'workflow', label: t('wizard.sourceWorkflow') },
                ]}
                style={{ marginBottom: 16 }}
              />
              {submitMode === 'template' ? (
                <Form.Item
                  name="template_id"
                  rules={[{ required: true, message: t('wizard.templateRequired') }]}
                >
                  <TemplatePicker
                    templates={templates}
                    taskType={taskType}
                    onPicked={handleTemplatePicked}
                  />
                </Form.Item>
              ) : (
                <div>
                  <Form.Item
                    name="workflow_id"
                    label={t('wizard.workflow')}
                    rules={[
                      {
                        required: submitMode === 'workflow',
                        message: t('wizard.workflowRequired'),
                      },
                    ]}
                    extra={t('wizard.workflowExtra')}
                  >
                    <Select
                      showSearch
                      aria-label={t('wizard.workflow')}
                      loading={workflowLoading}
                      placeholder={
                        workflowLoading ? t('wizard.workflowLoading') : t('wizard.workflowPlaceholder')
                      }
                      options={workflowOptions(workflows, taskType)}
                      optionFilterProp="label"
                      onChange={(value) => handleWorkflowPicked(String(value))}
                      notFoundContent={
                        workflowLoading ? null : t('wizard.workflowEmpty')
                      }
                    />
                  </Form.Item>
                  {selectedWorkflow ? (
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message={
                        <Space size={4} wrap>
                          <Typography.Text strong>
                            {selectedWorkflow.id}
                          </Typography.Text>
                          <Tag color="blue">{selectedWorkflow.clearance}</Tag>
                          <Tag>{selectedWorkflow.task_type}</Tag>
                          <Tag>{t('wizard.workflowStepsTag', { n: selectedWorkflow.step_count })}</Tag>
                        </Space>
                      }
                      description={t('wizard.workflowDistribution', {
                        title: selectedWorkflow.title,
                        distribution: selectedWorkflow.distribution_kinds.join(', ') || '—',
                      })}
                    />
                  ) : null}
                  <Form.Item
                    name="data_level"
                    label={t('wizard.clearanceLabel')}
                  >
                    <Select allowClear options={CLEARANCE_OPTIONS} placeholder={t('wizard.clearancePlaceholder')} />
                  </Form.Item>
                  <Form.Item
                    name="reviewer_uid"
                    label={t('wizard.reviewerLabel')}
                    extra={t('wizard.reviewerExtra')}
                  >
                    <Input placeholder={t('wizard.reviewerPlaceholder')} maxLength={128} />
                  </Form.Item>
                </div>
              )}
            </div>
          ) : null}

          {current === 2 ? (
            selectedTemplate ? (
              <StepParams
                template={selectedTemplate}
                form={form}
                onBack={() => setCurrent(1)}
                onNext={handleParamsNext}
              />
            ) : (
              <Alert type="warning" showIcon message={t('wizard.templateRequired')} />
            )
          ) : null}

          {current === 3 ? (
            <StepDistribution
              onBack={() => setCurrent(2)}
              onNext={() => {
                void handleDistributionNext();
              }}
            />
          ) : null}

          {current === 4 ? (
            <StepMcpTools onBack={() => setCurrent(3)} onNext={handleMcpNext} />
          ) : null}

          {current === 5 ? (
            <StepSchedule
              submitting={busy}
              onBack={() => setCurrent(4)}
              onSubmit={() => {
                void handleSubmit();
              }}
            />
          ) : null}
        </div>

        {current < 2 ? (
          <Space style={{ marginTop: 24 }}>
            <Button disabled={current === 0 || busy} onClick={() => setCurrent((step) => Math.max(0, step - 1))}>
              {t('common.previous')}
            </Button>
            <Button type="primary" loading={busy} onClick={() => void goNext()}>
              {t('common.next')}
            </Button>
          </Space>
        ) : null}
      </Card>
    </Form>
  );
}