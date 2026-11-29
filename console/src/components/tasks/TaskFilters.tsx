import { Input, Select, Space } from 'antd';
import { TASK_STATES, TASK_STATE_LABELS } from './taskOptions';
import { TASK_TYPE_META, TASK_TYPES, type TaskState, type TaskType } from '../../api/types';
import { t } from '../../i18n';

export interface TaskFiltersValue {
  state?: TaskState;
  task_type?: TaskType;
  q?: string;
}

export interface TaskFiltersProps {
  value: TaskFiltersValue;
  onChange: (next: TaskFiltersValue) => void;
  disabled?: boolean;
}

export function TaskFilters({ value, onChange, disabled = false }: TaskFiltersProps) {
  return (
    <Space wrap size="middle">
      <Select<TaskState>
        aria-label={t('task.list.filterState')}
        placeholder={t('task.list.allStates')}
        allowClear
        disabled={disabled}
        style={{ width: 150 }}
        value={value.state}
        onChange={(state) => onChange({ ...value, state })}
        options={TASK_STATES.map((state) => ({
          value: state,
          label: TASK_STATE_LABELS[state],
        }))}
      />
      <Select<TaskType>
        aria-label={t('task.list.filterType')}
        placeholder={t('task.list.allTypes')}
        allowClear
        disabled={disabled}
        style={{ width: 150 }}
        value={value.task_type}
        onChange={(taskType) => onChange({ ...value, task_type: taskType })}
        options={TASK_TYPES.map((taskType) => ({
          value: taskType,
          label: TASK_TYPE_META[taskType].label,
        }))}
      />
      <Input.Search
        aria-label={t('task.list.filterKeyword')}
        placeholder={t('task.list.keywordPlaceholder')}
        allowClear
        disabled={disabled}
        style={{ width: 240 }}
        value={value.q ?? ''}
        onChange={(event) => {
          const next = event.target.value;
          onChange({ ...value, q: next.length > 0 ? next : undefined });
        }}
      />
    </Space>
  );
}