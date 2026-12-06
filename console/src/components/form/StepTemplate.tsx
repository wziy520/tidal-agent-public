import { Card, Space, Tag, Typography } from 'antd';
import type { TaskType, Template } from '../../api/types';
import { localizedMap, t, tEnum } from '../../i18n';

export interface StepTemplateProps {
  templates: Template[];
  taskType: TaskType;
  value?: string;
  onChange: (template: Template) => void;
}

const GROUP_LABELS: Record<Template['group'], string> = localizedMap({
  platform: 'template.group.platform',
  team: 'template.group.team',
  personal: 'template.group.personal',
});

const GROUP_ORDER: Template['group'][] = ['platform', 'team', 'personal'];

function exampleHref(template: Template): string {
  const json = JSON.stringify(template.example_params, null, 2);
  return `data:application/json;charset=utf-8,${encodeURIComponent(json)}`;
}

export function StepTemplate({ templates, taskType, value, onChange }: StepTemplateProps) {
  const filtered = templates.filter((template) => template.task_type === taskType);
  if (filtered.length === 0) {
    return <Typography.Text type="secondary">{t('wizard.noTemplate')}</Typography.Text>;
  }

  return (
    <div>
      <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 12 }}>
        {t('wizard.templateHint')}
      </Typography.Text>
      {GROUP_ORDER.map((group) => {
        const groupTemplates = filtered.filter((template) => template.group === group);
        if (groupTemplates.length === 0) return null;
        return (
          <div key={group} style={{ marginBottom: 16 }}>
            <Typography.Text strong>{GROUP_LABELS[group]}</Typography.Text>
            <div
              role="radiogroup"
              aria-label={t('template.groupAria', { group: GROUP_LABELS[group] })}
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fill, minmax(260px, 1fr))',
                gap: 12,
                marginTop: 8,
              }}
            >
              {groupTemplates.map((template) => {
                const selected = template.id === value;
                return (
                  <div
                    key={template.id}
                    role="radio"
                    aria-checked={selected}
                    tabIndex={0}
                    onClick={() => onChange(template)}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        onChange(template);
                      }
                    }}
                    style={{ outline: selected ? '2px solid #1677ff' : 'none', borderRadius: 8 }}
                  >
                    <Card
                      size="small"
                      hoverable
                      style={{ height: '100%', background: selected ? '#e6f4ff' : undefined }}
                    >
                      <Space size={4} wrap>
                        <Typography.Text strong>{template.name}</Typography.Text>
                        <Tag>{template.version}</Tag>
                        {template.zero_code ? <Tag color="green">{t('template.zeroCode')}</Tag> : null}
                        {template.sensitivity === 'confidential' ? <Tag color="red">{t('template.confidential')}</Tag> : null}
                      </Space>
                      <Typography.Paragraph type="secondary" style={{ fontSize: 12, margin: '8px 0' }}>
                        {template.description}
                      </Typography.Paragraph>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {t('template.roles', { roles: template.roles.map(tEnum).join(t('common.listSeparator')) || t('template.genericRole') })}
                      </Typography.Text>
                      <div style={{ fontSize: 12, marginTop: 4 }}>
                        {t('template.artifacts', { artifacts: template.artifacts.length > 0 ? template.artifacts.join('、') : '—' })}
                      </div>
                      <a
                        href={exampleHref(template)}
                        download={`${template.id}-example.json`}
                        onClick={(event) => event.stopPropagation()}
                        style={{ fontSize: 12 }}
                      >
                        {t('template.downloadExample')}
                      </a>
                    </Card>
                  </div>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
}