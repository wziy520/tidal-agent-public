import { Alert, Button, Modal, Space, Typography } from 'antd';
import type { PersonalAccessTokenIssue } from '../../api/types';
import { t } from '../../i18n';
import { CopyButton } from '../common/CopyButton';

export interface PatSecretModalProps {
  issue: PersonalAccessTokenIssue | null;
  onClose: () => void;
}

/** 明文仅显示一次：关闭即销毁弹窗与明文 DOM，父组件同时清空 issue。 */
export function PatSecretModal({ issue, onClose }: PatSecretModalProps) {
  if (!issue) return null;
  return (
    <Modal
      open
      title={t('apiKeys.secretTitle')}
      maskClosable={false}
      closable
      onCancel={onClose}
      footer={
        <Space>
          <CopyButton text={issue.token} label={t('apiKeys.copySecret')} size="middle" />
          <Button type="primary" onClick={onClose}>
            {t('common.close')}
          </Button>
        </Space>
      }
    >
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 16 }}
        message={t('apiKeys.secretWarning')}
        description={t('apiKeys.secretNotice')}
      />
      <Typography.Paragraph>
        <Typography.Text
          code
          data-testid="pat-secret"
          style={{ wordBreak: 'break-all', fontSize: 13 }}
        >
          {issue.token}
        </Typography.Text>
      </Typography.Paragraph>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {issue.pat.name} · {issue.pat.id}
      </Typography.Text>
    </Modal>
  );
}