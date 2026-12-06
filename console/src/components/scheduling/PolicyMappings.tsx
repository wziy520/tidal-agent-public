import { Button, Card, Col, Input, InputNumber, Row, Select, Space, Typography } from 'antd';
import { DeleteOutlined, PlusOutlined } from '@ant-design/icons';
import type { PriorityBand, TaskType } from '../../api/types';
import { TASK_TYPES, TASK_TYPE_META } from '../../api/types';
import { t } from '../../i18n';
import type { BuWeightDraft } from './policyDraft';

export interface TaskTypeDefaultEditorProps {
  bands: PriorityBand[];
  value: Partial<Record<TaskType, number>>;
  onChange: (value: Partial<Record<TaskType, number>>) => void;
  disabled?: boolean;
}

/** task_type → band 默认映射（12 §1 task_type_defaults）。 */
export function TaskTypeDefaultEditor({
  bands,
  value,
  onChange,
  disabled = false,
}: TaskTypeDefaultEditorProps) {
  const options = bands.map((band, index) => ({ value: index, label: band.name || `#${index + 1}` }));
  return (
    <Card size="small" title={t('scheduling.mappings.title')} style={{ height: '100%' }}>
      <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 8 }}>
        {t('scheduling.mappings.hint')}
      </Typography.Text>
      <Row gutter={[8, 8]}>
        {TASK_TYPES.map((taskType) => (
          <Col span={24} key={taskType}>
            <Space style={{ width: '100%', justifyContent: 'space-between' }}>
              <Typography.Text>{TASK_TYPE_META[taskType].label}</Typography.Text>
              <Select
                aria-label={t('scheduling.mapping.defaultBandAria', { type: taskType })}
                value={value[taskType] ?? 0}
                options={options}
                onChange={(index) => onChange({ ...value, [taskType]: index })}
                style={{ width: 120 }}
                disabled={disabled}
              />
            </Space>
          </Col>
        ))}
      </Row>
    </Card>
  );
}

export interface BuWeightEditorProps {
  rows: BuWeightDraft[];
  onChange: (rows: BuWeightDraft[]) => void;
  disabled?: boolean;
}

/** BU 权重叠加（12 §1 bu_weights），编辑态用数组以支持空 key 校验。 */
export function BuWeightEditor({ rows, onChange, disabled = false }: BuWeightEditorProps) {
  const updateRow = (index: number, patch: Partial<BuWeightDraft>): void => {
    onChange(rows.map((row, current) => (current === index ? { ...row, ...patch } : row)));
  };

  return (
    <Card
      size="small"
      title={t('scheduling.bu.title')}
      style={{ height: '100%' }}
      extra={
        <Button
          size="small"
          icon={<PlusOutlined />}
          aria-label={t('scheduling.bu.add')}
          onClick={() => onChange([...rows, { bu: '', weight: 1 }])}
          disabled={disabled}
        >
          {t('scheduling.bu.add')}
        </Button>
      }
    >
      <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 8 }}>
        {t('scheduling.bu.hint')}
      </Typography.Text>
      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        {rows.map((row, index) => (
          <Space key={`${index}-${row.bu}`} style={{ width: '100%' }}>
            <Input
              aria-label={t('scheduling.bu.nameAria', { name: String(row.bu || index + 1) })}
              value={row.bu}
              onChange={(event) => updateRow(index, { bu: event.target.value })}
              placeholder={t('scheduling.bu.key')}
              disabled={disabled}
            />
            <InputNumber
              aria-label={t('scheduling.bu.weightAria', { name: String(row.bu || index + 1) })}
              value={row.weight}
              min={0}
              step={0.1}
              onChange={(value) => updateRow(index, { weight: value ?? 0 })}
              disabled={disabled}
              style={{ width: 100 }}
            />
            <Button
              type="text"
              danger
              aria-label={t('scheduling.bu.removeAria', { name: String(row.bu || index + 1) })}
              icon={<DeleteOutlined />}
              onClick={() => onChange(rows.filter((_row, current) => current !== index))}
              disabled={disabled}
            />
          </Space>
        ))}
      </Space>
    </Card>
  );
}