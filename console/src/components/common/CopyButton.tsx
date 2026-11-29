import { CopyOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import { t } from '../../i18n';
import { copyText } from '../../utils/clipboard';
import { notify } from '../../utils/notify';

export interface CopyButtonProps {
  text: string;
  label?: string;
  size?: 'small' | 'middle' | 'large';
}

export function CopyButton({ text, label, size = 'small' }: CopyButtonProps) {
  const handleCopy = async (): Promise<void> => {
    try {
      await copyText(text);
      notify.success(t('common.copied'));
    } catch {
      notify.error(t('common.copyFailed'));
    }
  };

  return (
    <Button size={size} icon={<CopyOutlined />} onClick={() => void handleCopy()}>
      {label ?? t('common.copy')}
    </Button>
  );
}