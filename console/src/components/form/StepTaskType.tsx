import { Card, Tag, Typography } from 'antd';
import { TASK_TYPE_META, TASK_TYPES, type TaskType } from '../../api/types';
import { t } from '../../i18n';

export interface StepTaskTypeProps {
  value?: TaskType;
  onChange?: (taskType: TaskType) => void;
}

export function StepTaskType({ value, onChange }: StepTaskTypeProps) {
  return (
    <div
      role="radiogroup"
      aria-label={t('wizard.step.type')}
      style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(200px, 1fr))', gap: 12 }}
    >
      {TASK_TYPES.map((taskType) => {
        const meta = TASK_TYPE_META[taskType];
        const selected = value === taskType;
        return (
          <div
            key={taskType}
            role="radio"
            aria-checked={selected}
            tabIndex={0}
            onClick={() => onChange?.(taskType)}
            onKeyDown={(event) => {
              if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                onChange?.(taskType);
              }
            }}
            style={{ outline: selected ? '2px solid #1677ff' : 'none', borderRadius: 8 }}
          >
            <Card size="small" hoverable style={{ height: '100%', background: selected ? '#e6f4ff' : undefined }}>
              <Typography.Text strong>{meta.label}</Typography.Text>
              {selected ? (
                <Tag color="blue" style={{ marginLeft: 8 }}>
                  {t('wizard.selected')}
                </Tag>
              ) : null}
              <Typography.Paragraph type="secondary" style={{ fontSize: 12, margin: '8px 0 0' }}>
                {meta.description}
              </Typography.Paragraph>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {t('wizard.typeDuration')}
              </Typography.Text>
            </Card>
          </div>
        );
      })}
    </div>
  );
}