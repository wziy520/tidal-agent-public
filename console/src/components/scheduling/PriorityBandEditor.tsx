import { useState } from 'react';
import { Button, Card, Input, InputNumber, Select, Space, Switch, Tag, Typography } from 'antd';
import { ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined, PlusOutlined } from '@ant-design/icons';
import type { PriorityBand } from '../../api/types';
import { TASK_TYPES, TASK_TYPE_META } from '../../api/types';
import { t } from '../../i18n';

export interface PriorityBandEditorProps {
  bands: PriorityBand[];
  onChange: (bands: PriorityBand[]) => void;
  disabled?: boolean;
}

const TASK_TYPE_OPTIONS = TASK_TYPES.map((type) => ({
  value: type,
  label: `${TASK_TYPE_META[type].label}（${type}）`,
}));

const DEFAULT_BAND: PriorityBand = { name: '', weight: 10, match: {}, preempt_lower: false };

export function PriorityBandEditor({ bands, onChange, disabled = false }: PriorityBandEditorProps) {
  const [dragIndex, setDragIndex] = useState<number | null>(null);

  const updateBand = (index: number, patch: Partial<PriorityBand>): void => {
    onChange(
      bands.map((band, current) =>
        current === index
          ? {
              ...band,
              ...patch,
              match: patch.match ? { ...band.match, ...patch.match } : band.match,
            }
          : band,
      ),
    );
  };

  const moveBand = (from: number, to: number): void => {
    if (to < 0 || to >= bands.length) return;
    const next = [...bands];
    const [moved] = next.splice(from, 1);
    next.splice(to, 0, moved);
    onChange(next);
  };

  const removeBand = (index: number): void => {
    onChange(bands.filter((_band, current) => current !== index));
  };

  const addBand = (): void => {
    onChange([...bands, { ...DEFAULT_BAND, name: `P${bands.length}` }]);
  };

  const handleDrop = (target: number): void => {
    if (dragIndex === null || dragIndex === target) return;
    moveBand(dragIndex, target);
    setDragIndex(null);
  };

  return (
    <Card
      size="small"
      title={t('scheduling.bands.title')}
      extra={
        <Button
          size="small"
          icon={<PlusOutlined />}
          aria-label={t('scheduling.bands.add')}
          onClick={addBand}
          disabled={disabled}
        >
          {t('scheduling.bands.add')}
        </Button>
      }
    >
      <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 8 }}>
        {t('scheduling.bands.hint')}
      </Typography.Text>
      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        {bands.map((band, index) => (
          <div
            key={`${index}-${band.name}`}
            data-testid="band-row"
            draggable={!disabled}
            onDragStart={() => setDragIndex(index)}
            onDragOver={(event) => event.preventDefault()}
            onDrop={(event) => {
              event.preventDefault();
              handleDrop(index);
            }}
            onDragEnd={() => setDragIndex(null)}
            style={{
              border: '1px solid rgba(5, 5, 5, 0.08)',
              borderRadius: 6,
              padding: 8,
              background: dragIndex === index ? 'rgba(14, 116, 144, 0.06)' : undefined,
            }}
          >
            <Space wrap size={[8, 8]} align="center">
              <Tag color="blue">#{index + 1}</Tag>
              <Input
                data-testid="band-name"
                aria-label={t('scheduling.band.nameAria', { name: band.name || `Band ${index + 1}` })}
                value={band.name}
                onChange={(event) => updateBand(index, { name: event.target.value })}
                placeholder={t('scheduling.bands.name')}
                style={{ width: 96 }}
                disabled={disabled}
              />
              <InputNumber
                aria-label={t('scheduling.band.weightAria', { name: band.name || `Band ${index + 1}` })}
                value={band.weight}
                min={0}
                step={1}
                onChange={(value) => updateBand(index, { weight: value ?? 0 })}
                style={{ width: 120 }}
                disabled={disabled}
              />
              <Select
                allowClear
                aria-label={t('scheduling.band.taskTypeAria', { name: band.name || `Band ${index + 1}` })}
                placeholder={t('scheduling.bands.taskType')}
                value={band.match.task_type}
                options={TASK_TYPE_OPTIONS}
                onChange={(value) =>
                  updateBand(index, { match: { task_type: value ?? undefined } })
                }
                style={{ width: 210 }}
                disabled={disabled}
              />
              <Input
                aria-label={t('scheduling.band.buAria', { name: band.name || `Band ${index + 1}` })}
                value={band.match.bu ?? ''}
                onChange={(event) =>
                  updateBand(index, { match: { bu: event.target.value || undefined } })
                }
                placeholder={t('scheduling.bands.bu')}
                style={{ width: 130 }}
                disabled={disabled}
              />
              <InputNumber
                aria-label={t('scheduling.band.priorityAria', { name: band.name || `Band ${index + 1}` })}
                value={band.match.priority_min}
                min={0}
                max={100}
                step={5}
                onChange={(value) =>
                  updateBand(index, {
                    match: { priority_min: value === null ? undefined : value },
                  })
                }
                style={{ width: 150 }}
                disabled={disabled}
              />
              <Space size={2}>
                <Switch
                  size="small"
                  aria-label={t('scheduling.band.preemptAria', { name: band.name || `Band ${index + 1}` })}
                  checked={band.preempt_lower}
                  onChange={(checked) => updateBand(index, { preempt_lower: checked })}
                  disabled={disabled}
                />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {t('scheduling.bands.preempt')}
                </Typography.Text>
              </Space>
              <Space size={0}>
                <Button
                  size="small"
                  type="text"
                  aria-label={t('scheduling.bands.moveUp', { name: band.name })}
                  icon={<ArrowUpOutlined />}
                  onClick={() => moveBand(index, index - 1)}
                  disabled={disabled || index === 0}
                />
                <Button
                  size="small"
                  type="text"
                  aria-label={t('scheduling.bands.moveDown', { name: band.name })}
                  icon={<ArrowDownOutlined />}
                  onClick={() => moveBand(index, index + 1)}
                  disabled={disabled || index === bands.length - 1}
                />
                <Button
                  size="small"
                  type="text"
                  danger
                  aria-label={t('scheduling.bands.remove', { name: band.name })}
                  icon={<DeleteOutlined />}
                  onClick={() => removeBand(index)}
                  disabled={disabled || bands.length <= 1}
                />
              </Space>
            </Space>
          </div>
        ))}
      </Space>
    </Card>
  );
}