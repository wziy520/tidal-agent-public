import { useEffect } from 'react';
import { App as AntdApp } from 'antd';
import { notify } from '../../utils/notify';

/** 把 AntD App.useApp() 的通知能力注入 notify 适配层（避免静态方法脱离主题上下文）。 */
export function NotifyBridge() {
  const { message, notification } = AntdApp.useApp();

  useEffect(() => {
    notify.setHandler((level, text, description) => {
      if (level === 'error' && description) {
        notification.error({ message: text, description });
        return;
      }
      message[level](text);
    });
    return () => notify.clear();
  }, [message, notification]);

  return null;
}