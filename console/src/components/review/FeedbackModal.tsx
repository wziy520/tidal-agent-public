import { useEffect } from 'react';
import { Button, Divider, Form, Input, InputNumber, Modal, Rate, Space, Typography } from 'antd';
import type { FeedbackCreate } from '../../api/reviewTypes';
import { useSubmitFeedback } from '../../hooks/useFeedback';
import { t } from '../../i18n';
import { notify } from '../../utils/notify';

const MAX_TIME_SAVED_HOURS = 10_000;

export interface FeedbackTarget {
  taskId: string;
  title: string;
}

export interface FeedbackModalProps {
  open: boolean;
  /** 单条采纳传 1 项；批量采纳传全部，合并为一次表单。 */
  targets: FeedbackTarget[];
  onClose: () => void;
}

type FeedbackFormValues = FeedbackCreate & Record<string, unknown>;

function hoursField(target: FeedbackTarget, multiple: boolean): string {
  return multiple ? `hours_${target.taskId}` : 'time_saved_hours';
}

/**
 * 采纳后的用户度量反馈（Spec 15 §2）：人时自评 / 质量 / 有用性 / 建议。
 * 批量采纳时只弹一次，逐项填写人时后统一提交，避免连续弹窗。
 */
export function FeedbackModal({ open, targets, onClose }: FeedbackModalProps) {
  const [form] = Form.useForm<FeedbackFormValues>();
  const submitMutation = useSubmitFeedback();
  const multiple = targets.length > 1;

  useEffect(() => {
    if (open) form.resetFields();
  }, [open, targets, form]);

  const handleFinish = async (values: FeedbackFormValues): Promise<void> => {
    if (targets.length === 0) return;
    const shared = {
      quality_rating: values.quality_rating,
      usefulness: values.usefulness,
      suggestions: values.suggestions ?? '',
    };
    try {
      await Promise.all(
        targets.map((target) =>
          submitMutation.mutateAsync({
            taskId: target.taskId,
            payload: {
              ...shared,
              time_saved_hours: Number(values[hoursField(target, multiple)]),
            },
          }),
        ),
      );
      notify.success(t('feedback.done'));
      onClose();
    } catch {
      // API 层已统一 toast；保留表单以便重试。
    }
  };

  const title = multiple
    ? t('feedback.batchTitle', { n: targets.length })
    : t('feedback.title');

  return (
    <Modal
      open={open}
      title={title}
      onCancel={onClose}
      footer={null}
      width={560}
      destroyOnHidden
    >
      <Typography.Paragraph className="feedback-modal__lead">
        {multiple ? t('feedback.batchSubtitle', { n: targets.length }) : null}
        {t('feedback.subtitle')}
      </Typography.Paragraph>
      <Form<FeedbackFormValues>
        form={form}
        layout="vertical"
        onFinish={(values) => void handleFinish(values)}
      >
        {multiple ? (
          <div data-testid="feedback-batch-targets">
            {targets.map((target, index) => (
              <div key={target.taskId}>
                <Form.Item
                  name={hoursField(target, multiple)}
                  label={`${t('feedback.timeSaved')} · ${target.title}`}
                  rules={[
                    { required: true, message: t('feedback.timeSavedRequired') },
                    {
                      type: 'number',
                      min: 0,
                      max: MAX_TIME_SAVED_HOURS,
                      message: t('feedback.timeSavedRange'),
                    },
                  ]}
                >
                  <InputNumber
                    min={0}
                    max={MAX_TIME_SAVED_HOURS}
                    step={0.5}
                    precision={1}
                    style={{ width: '100%' }}
                    placeholder={t('feedback.timeSavedPlaceholder')}
                    aria-label={`${t('feedback.timeSaved')} · ${target.title}`}
                  />
                </Form.Item>
                {index < targets.length - 1 ? (
                  <Divider style={{ margin: '0 0 8px' }} />
                ) : null}
              </div>
            ))}
          </div>
        ) : (
          <Form.Item
            name="time_saved_hours"
            label={t('feedback.timeSaved')}
            rules={[
              { required: true, message: t('feedback.timeSavedRequired') },
              {
                type: 'number',
                min: 0,
                max: MAX_TIME_SAVED_HOURS,
                message: t('feedback.timeSavedRange'),
              },
            ]}
          >
            <InputNumber
              min={0}
              max={MAX_TIME_SAVED_HOURS}
              step={0.5}
              precision={1}
              style={{ width: '100%' }}
              placeholder={t('feedback.timeSavedPlaceholder')}
            />
          </Form.Item>
        )}
        <Form.Item
          name="quality_rating"
          label={t('feedback.quality')}
          rules={[{ required: true, message: t('feedback.qualityRequired') }]}
        >
          <Rate count={5} aria-label={t('feedback.quality')} />
        </Form.Item>
        <Form.Item
          name="usefulness"
          label={t('feedback.usefulness')}
          rules={[{ required: true, message: t('feedback.usefulnessRequired') }]}
        >
          <Rate count={5} aria-label={t('feedback.usefulness')} />
        </Form.Item>
        <Form.Item name="suggestions" label={t('feedback.suggestions')}>
          <Input.TextArea
            rows={3}
            maxLength={2000}
            showCount
            placeholder={t('feedback.suggestionsPlaceholder')}
          />
        </Form.Item>
        <Space style={{ width: '100%', justifyContent: 'flex-end' }}>
          <Button onClick={onClose}>{t('feedback.skip')}</Button>
          <Button type="primary" htmlType="submit" loading={submitMutation.isPending}>
            {t('feedback.submit')}
          </Button>
        </Space>
      </Form>
    </Modal>
  );
}