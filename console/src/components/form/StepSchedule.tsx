import { Button, DatePicker, Form, Radio, Slider, Space, Typography } from 'antd';
import dayjs, { type Dayjs } from 'dayjs';
import { t } from '../../i18n';

export interface StepScheduleProps {
  submitting: boolean;
  onBack: () => void;
  onSubmit: () => void;
}

export function StepSchedule({ submitting, onBack, onSubmit }: StepScheduleProps) {
  const form = Form.useFormInstance();
  const priority = Form.useWatch('priority', form);

  return (
    <div>
      <Form.Item
        name="deadline"
        label={t('wizard.deadline')}
        rules={[
          { required: true, message: t('wizard.deadlineRequired') },
          {
            validator: async (_rule, value: Dayjs | null | undefined) => {
              if (!value) return;
              if (value.isBefore(dayjs().add(5, 'minute'))) {
                throw new Error(t('wizard.deadlineTooSoon'));
              }
            },
          },
        ]}
        extra={t('wizard.deadlineHint')}
      >
        <DatePicker
          showTime={{ format: 'HH:mm' }}
          format="YYYY-MM-DD HH:mm"
          style={{ width: 260 }}
          disabledDate={(current) => current.isBefore(dayjs().startOf('day'))}
          placeholder={t('wizard.deadlinePlaceholder')}
        />
      </Form.Item>

      <Form.Item
        name="priority"
        label={t('wizard.priority')}
        extra={t('wizard.priorityHint')}
      >
        <Slider min={0} max={100} marks={{ 30: t('wizard.markLow'), 50: t('wizard.markNormal'), 80: t('wizard.markHigh') }} />
      </Form.Item>
      <Space style={{ marginBottom: 24 }} wrap>
        <Typography.Text type="secondary">{t('wizard.preset')}</Typography.Text>
        <Radio.Group
          value={priority}
          onChange={(event) => form.setFieldValue('priority', Number(event.target.value))}
          optionType="button"
          options={[
            { label: t('wizard.priorityLow'), value: 30 },
            { label: t('wizard.priorityNormal'), value: 50 },
            { label: t('wizard.priorityHigh'), value: 80 },
          ]}
        />
      </Space>

      <Space>
        <Button onClick={onBack} disabled={submitting}>
          {t('common.previous')}
        </Button>
        <Button type="primary" loading={submitting} onClick={onSubmit}>
          {submitting ? t('wizard.submitting') : t('wizard.submit')}
        </Button>
      </Space>
    </div>
  );
}