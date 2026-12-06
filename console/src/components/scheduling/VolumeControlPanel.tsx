import {
  Button,
  Card,
  Col,
  Divider,
  Input,
  InputNumber,
  Row,
  Slider,
  Space,
  Typography,
} from 'antd';
import { DeleteOutlined, PlusOutlined } from '@ant-design/icons';
import { localizedMeta, t } from '../../i18n';
import {
  VOLUME_LIMITS,
  clampVolumeValue,
  type TenantOverrideDraft,
  type VolumeDraft,
  type VolumeNumericField,
} from './policyDraft';

export type { VolumeDraft } from './policyDraft';

export interface VolumeControlPanelProps {
  value: VolumeDraft;
  onChange: (value: VolumeDraft) => void;
  disabled?: boolean;
}

interface NumericFieldMeta {
  field: VolumeNumericField;
  label: string;
  step: number;
}

const NUMERIC_FIELDS: NumericFieldMeta[] = localizedMeta([
  {
    field: 'global_concurrency_cap',
    label: 'scheduling.volume.globalCap',
    step: 100,
  },
  {
    field: 'admission_rate_per_cycle',
    label: 'scheduling.volume.admissionRate',
    step: 10,
  },
  {
    field: 'cycle_interval_s',
    label: 'scheduling.volume.cycleInterval',
    step: 1,
  },
  {
    field: 'density_cap_per_node',
    label: 'scheduling.volume.densityCap',
    step: 1,
  },
  {
    field: 'batch_max',
    label: 'scheduling.volume.batchMax',
    step: 50,
  },
]);

export function VolumeControlPanel({ value, onChange, disabled = false }: VolumeControlPanelProps) {
  const setField = (field: VolumeNumericField, next: number): void => {
    onChange({ ...value, [field]: clampVolumeValue(field, next) });
  };

  const updateOverride = (index: number, patch: Partial<TenantOverrideDraft>): void => {
    onChange({
      ...value,
      overrides: value.overrides.map((row, current) =>
        current === index ? { ...row, ...patch } : row,
      ),
    });
  };

  return (
    <Card size="small" title={t('scheduling.volume.title')}>
      <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 12 }}>
        {t('scheduling.volume.hint')}
      </Typography.Text>

      <Space direction="vertical" size={12} style={{ width: '100%' }}>
        {NUMERIC_FIELDS.map(({ field, label, step }) => {
          const limits = VOLUME_LIMITS[field];
          return (
            <Row key={field} gutter={[12, 4]} align="middle">
              <Col xs={24} md={7}>
                <Typography.Text>{label}</Typography.Text>
              </Col>
              <Col xs={24} md={12}>
                <Slider
                  min={limits.min}
                  max={limits.max}
                  step={step}
                  value={value[field]}
                  onChange={(next) => setField(field, next)}
                  disabled={disabled}
                  ariaLabelForHandle={t('scheduling.volume.sliderAria', { label })}
                  tooltip={{ formatter: (next) => (typeof next === 'number' ? next : '') }}
                />
              </Col>
              <Col xs={24} md={5}>
                <InputNumber
                  aria-label={t('scheduling.volume.inputAria', { label })}
                  min={limits.min}
                  max={limits.max}
                  step={step}
                  value={value[field]}
                  onChange={(next) => setField(field, next ?? limits.min)}
                  disabled={disabled}
                  style={{ width: '100%' }}
                />
              </Col>
            </Row>
          );
        })}
      </Space>

      <Divider style={{ margin: '16px 0 12px' }} />

      <Space style={{ width: '100%', justifyContent: 'space-between', marginBottom: 8 }}>
        <Typography.Text strong>{t('scheduling.volume.perTenant')}</Typography.Text>
        <Button
          size="small"
          icon={<PlusOutlined />}
          aria-label={t('scheduling.volume.addOverride')}
          onClick={() =>
            onChange({
              ...value,
              overrides: [...value.overrides, { tenant: '', max_concurrent: 10, rate: 5 }],
            })
          }
          disabled={disabled}
        >
          {t('scheduling.volume.addOverride')}
        </Button>
      </Space>

      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        {value.overrides.map((row, index) => (
          <Space key={`${index}-${row.tenant}`} wrap>
            <Input
              aria-label={t('scheduling.volume.overrideTenantAria', { n: index + 1 })}
              value={row.tenant}
              placeholder={t('scheduling.volume.tenant')}
              onChange={(event) => updateOverride(index, { tenant: event.target.value })}
              disabled={disabled}
              style={{ width: 180 }}
            />
            <InputNumber
              aria-label={t('scheduling.volume.overrideConcurrentAria', { n: index + 1 })}
              value={row.max_concurrent}
              min={0}
              onChange={(next) => updateOverride(index, { max_concurrent: next ?? 0 })}
              disabled={disabled}
              style={{ width: 120 }}
            />
            <InputNumber
              aria-label={t('scheduling.volume.overrideRateAria', { n: index + 1 })}
              value={row.rate}
              min={0}
              onChange={(next) => updateOverride(index, { rate: next ?? 0 })}
              disabled={disabled}
              style={{ width: 100 }}
            />
            <Button
              type="text"
              danger
              aria-label={t('scheduling.volume.removeOverride', {
                tenant: row.tenant || index + 1,
              })}
              icon={<DeleteOutlined />}
              onClick={() =>
                onChange({
                  ...value,
                  overrides: value.overrides.filter((_row, current) => current !== index),
                })
              }
              disabled={disabled}
            />
          </Space>
        ))}
      </Space>
    </Card>
  );
}