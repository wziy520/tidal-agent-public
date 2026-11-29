import { useEffect } from 'react';
import { Form, Input, Modal, Switch, Typography } from 'antd';
import { SECONDARY_TEXT_COLOR, type ReviewItem } from '../../api/reviewTypes';
import { useRejectReview } from '../../hooks/useReview';
import { t } from '../../i18n';
import { notify } from '../../utils/notify';

interface RejectFormValues {
  feedback: string;
  rerun: boolean;
}

export interface RejectDialogProps {
  open: boolean;
  item: ReviewItem | null;
  onClose: () => void;
}

/** 驳回闭环：反馈文本必填 + rerun 开关（附反馈重跑）。 */
export function RejectDialog({ open, item, onClose }: RejectDialogProps) {
  const [form] = Form.useForm<RejectFormValues>();
  const rejectMutation = useRejectReview();

  useEffect(() => {
    if (open) form.resetFields();
  }, [open, form]);

  const handleFinish = async (values: RejectFormValues): Promise<void> => {
    if (!item) return;
    try {
      const result = await rejectMutation.mutateAsync({
        taskId: item.task_id,
        payload: { feedback: values.feedback.trim(), rerun: values.rerun === true },
      });
      notify.success(
        result.rerun_task_id ? t('review.reject.rerunDone') : t('review.reject.done'),
      );
      onClose();
    } catch {
      // API 层已统一 toast；保持对话框打开以便重试。
    }
  };

  return (
    <Modal
      open={open}
      title={t('review.reject.title')}
      okText={t('review.reject.confirm')}
      cancelText={t('common.cancel')}
      confirmLoading={rejectMutation.isPending}
      onCancel={onClose}
      onOk={() => form.submit()}
      destroyOnHidden
    >
      <Typography.Paragraph style={{ fontSize: 12, color: SECONDARY_TEXT_COLOR }}>
        {item?.title}
      </Typography.Paragraph>
      <Form<RejectFormValues>
        form={form}
        layout="vertical"
        initialValues={{ rerun: false }}
        onFinish={(values) => void handleFinish(values)}
      >
        <Form.Item
          name="feedback"
          label={t('review.reject.feedback')}
          rules={[
            { required: true, whitespace: true, message: t('review.reject.feedbackRequired') },
            { max: 2000, message: t('form.maxLength', { n: 2000 }) },
          ]}
        >
          <Input.TextArea
            rows={4}
            maxLength={2000}
            showCount
            placeholder={t('review.reject.feedbackPlaceholder')}
          />
        </Form.Item>
        <Form.Item
          name="rerun"
          label={t('review.reject.rerun')}
          valuePropName="checked"
          extra={t('review.reject.rerunHint')}
        >
          <Switch aria-label={t('review.reject.rerun')} />
        </Form.Item>
      </Form>
    </Modal>
  );
}