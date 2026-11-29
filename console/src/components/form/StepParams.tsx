import { Alert, Button, Space, Typography, type FormInstance } from 'antd';
import type { Template } from '../../api/types';
import { t } from '../../i18n';
import { notify } from '../../utils/notify';
import { ParamFormRenderer } from './ParamFormRenderer';
import type { WizardFormValues } from './wizardTypes';

export interface StepParamsProps {
  template: Template;
  form: FormInstance<WizardFormValues>;
  onBack: () => void;
  onNext: () => Promise<void>;
}

export function StepParams({ template, form, onBack, onNext }: StepParamsProps) {
  const fields = Object.keys(template.params_schema.properties);

  const fillExample = (): void => {
    form.setFieldValue('params', { ...template.example_params });
    notify.success(t('wizard.exampleFilled'));
  };

  return (
    <div>
      <Space style={{ justifyContent: 'space-between', width: '100%', marginBottom: 8 }} wrap>
        <Typography.Text type="secondary">
          {t('wizard.paramsSummary', { name: template.name, version: template.version, count: fields.length })}
        </Typography.Text>
        <Button size="small" onClick={fillExample}>
          {t('wizard.fillExample')}
        </Button>
      </Space>
      {template.zero_code ? null : (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('wizard.advanced')}
          description={t('wizard.techParamsDesc')}
        />
      )}
      <ParamFormRenderer schema={template.params_schema} onSchemaError={(errors) => {
        if (errors.length > 0) notify.warning(t('form.unsupported'));
      }} />
      <Space style={{ marginTop: 24 }}>
        <Button onClick={onBack}>{t('common.previous')}</Button>
        <Button type="primary" onClick={() => void onNext()}>
          {t('common.next')}
        </Button>
      </Space>
    </div>
  );
}