import { useEffect } from 'react';
import { Form, Input, Modal, Typography } from 'antd';
import { SECONDARY_TEXT_COLOR, type ReviewItem } from '../../api/reviewTypes';
import { useAdoptWithEdits } from '../../hooks/useReview';
import { t } from '../../i18n';
import { notify } from '../../utils/notify';

interface EditFormValues {
  edited_artifact: string;
}

export interface EditAdoptModalProps {
  open: boolean;
  item: ReviewItem | null;
  onClose: () => void;
  /** 修改后采纳成功：父级接手度量反馈弹窗。 */
  onAdopted: (item: ReviewItem) => void;
}

export function EditAdoptModal({ open, item, onClose, onAdopted }: EditAdoptModalProps) {
  const [form] = Form.useForm<EditFormValues>();
  const editMutation = useAdoptWithEdits();

  useEffect(() => {
    if (open && item) {
      form.setFieldsValue({
        edited_artifact: item.document_preview ?? item.diff_summary,
      });
    }
  }, [open, item, form]);

  const handleFinish = async (values: EditFormValues): Promise<void> => {
    if (!item) return;
    try {
      await editMutation.mutateAsync({
        taskId: item.task_id,
        payload: { edited_artifact: values.edited_artifact },
      });
      notify.success(t('review.edit.done'));
      if (item) onAdopted(item);
      onClose();
    } catch {
      // API 层已统一 toast。
    }
  };

  return (
    <Modal
      open={open}
      title={t('review.edit.title')}
      okText={t('review.edit.confirm')}
      cancelText={t('common.cancel')}
      confirmLoading={editMutation.isPending}
      onCancel={onClose}
      onOk={() => form.submit()}
      width={720}
      destroyOnHidden
    >
      <Typography.Paragraph style={{ fontSize: 12, color: SECONDARY_TEXT_COLOR }}>
        {t('review.edit.intro')}
      </Typography.Paragraph>
      <Form<EditFormValues> form={form} layout="vertical" onFinish={(values) => void handleFinish(values)}>
        <Form.Item
          name="edited_artifact"
          label={t('review.edit.content')}
          rules={[
            { required: true, whitespace: true, message: t('review.edit.required') },
          ]}
        >
          <Input.TextArea rows={12} placeholder={t('review.edit.placeholder')} />
        </Form.Item>
      </Form>
    </Modal>
  );
}