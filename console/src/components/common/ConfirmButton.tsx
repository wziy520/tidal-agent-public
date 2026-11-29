import { useState, type ReactNode } from 'react';
import { Button, Popconfirm } from 'antd';
import { t } from '../../i18n';

export interface ConfirmButtonProps {
  children: ReactNode;
  title: string;
  description?: string;
  danger?: boolean;
  onConfirm: () => void | Promise<void>;
}

export function ConfirmButton({
  children,
  title,
  description,
  danger = false,
  onConfirm,
}: ConfirmButtonProps) {
  const [loading, setLoading] = useState(false);

  const handleConfirm = async (): Promise<void> => {
    setLoading(true);
    try {
      await onConfirm();
    } finally {
      setLoading(false);
    }
  };

  return (
    <Popconfirm
      title={title}
      description={description}
      okText={t('common.confirm')}
      cancelText={t('common.cancel')}
      okButtonProps={{ danger }}
      onConfirm={() => {
        void handleConfirm();
      }}
    >
      <Button danger={danger} loading={loading} size="small">
        {children}
      </Button>
    </Popconfirm>
  );
}