import { Button, Layout, Typography } from 'antd';
import { LogoutOutlined, UserOutlined } from '@ant-design/icons';
import { ROLE_META, type SessionUser } from '../../api/types';
import { PresetMetaTag } from '../common/MetaTag';
import { t } from '../../i18n';

export interface TopBarProps {
  user: SessionUser;
  onLogout: () => void;
}

export function TopBar({ user, onLogout }: TopBarProps) {
  return (
    <Layout.Header className="app-topbar">
      <div className="app-topbar__context">
        <span className="app-topbar__dot" aria-hidden="true" />
        <span>{t('app.environment')}</span>
        <span aria-hidden="true">·</span>
        <span>{user.tenantId}</span>
      </div>
      <div className="app-topbar__user">
        <UserOutlined aria-hidden="true" />
        <Typography.Text strong>{user.displayName}</Typography.Text>
        <PresetMetaTag
          color={user.role === 'platform-admin' ? 'red' : user.role === 'employee' ? 'default' : 'blue'}
        >
          {ROLE_META[user.role].label}
        </PresetMetaTag>
        <Button
          size="small"
          type="text"
          icon={<LogoutOutlined />}
          onClick={onLogout}
          aria-label={t('login.logout')}
        >
          <span className="topbar-logout-label">{t('login.logout')}</span>
        </Button>
      </div>
    </Layout.Header>
  );
}