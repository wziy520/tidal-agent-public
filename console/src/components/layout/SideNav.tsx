import { Layout, Menu, type MenuProps } from 'antd';
import { Link, useLocation } from 'react-router-dom';
import {
  ApiOutlined,
  AuditOutlined,
  BarChartOutlined,
  BellOutlined,
  CalendarOutlined,
  DashboardOutlined,
  FileTextOutlined,
  FundOutlined,
  KeyOutlined,
  SafetyCertificateOutlined,
  SettingOutlined,
  UnorderedListOutlined,
} from '@ant-design/icons';
import { useAuth } from '../../auth/useAuth';
import { t } from '../../i18n';

export interface SideNavProps {
  collapsed: boolean;
  onCollapse: (collapsed: boolean) => void;
}

function selectedKey(pathname: string): string {
  if (pathname.startsWith('/review')) return '/review';
  if (pathname.startsWith('/showback')) return '/showback';
  if (pathname.startsWith('/subscriptions')) return '/subscriptions';
  if (pathname.startsWith('/tasks/new')) return '/tasks/new';
  if (pathname.startsWith('/tasks')) return '/tasks';
  if (pathname.startsWith('/dashboard')) return '/dashboard';
  if (pathname.startsWith('/usage')) return '/usage';
  if (pathname.startsWith('/credentials')) return '/credentials';
  if (pathname.startsWith('/mcp')) return '/mcp';
  if (pathname.startsWith('/settings/api-keys')) return '/settings/api-keys';
  if (pathname.startsWith('/api-docs')) return '/api-docs';
  if (pathname.startsWith('/notifications')) return '/notifications';
  if (pathname.startsWith('/settlements')) return '/settlements';
  if (pathname.startsWith('/admin')) return '/admin';
  return '/review';
}

function BrandMark() {
  return (
    <span className="app-brand__mark" aria-hidden="true">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none">
        <path
          d="M3 14c3.2 0 3.2-4 6.4-4s3.2 4 6.4 4 3.2-4 5.2-4"
          stroke="currentColor"
          strokeWidth="1.9"
          strokeLinecap="round"
        />
        <path
          d="M3 9c3.2 0 3.2-4 6.4-4s3.2 4 6.4 4 3.2-4 5.2-4"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
          opacity="0.55"
        />
        <path
          d="M3 19c3.2 0 3.2-4 6.4-4s3.2 4 6.4 4 3.2-4 5.2-4"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
          opacity="0.35"
        />
      </svg>
    </span>
  );
}

export function SideNav({ collapsed, onCollapse }: SideNavProps) {
  const location = useLocation();
  const { hasRole } = useAuth();

  const groupLabel = (text: string) => <span>{text}</span>;

  // P1-11 / Q5: chargeback is downgraded to a sub-view of the value dashboard.
  // The standalone 「结算」一级入口 is gone; the settlement API/route stays
  // available from the 价值看板 page as 「账单 / 成本导出」.
  const governanceItems = hasRole('tenant-admin', 'platform-admin', 'auditor')
    ? [
        {
          key: '/admin',
          icon: <SettingOutlined />,
          label: <Link to="/admin">{t('nav.admin')}</Link>,
        },
      ]
    : [];

  // 13 项平铺改为三组：工作台 / 执行与接入 / 治理；新建任务由任务页 CTA 承担。
  const items: MenuProps['items'] = [
    {
      type: 'group',
      key: 'workspace',
      label: groupLabel(t('nav.group.workspace')),
      children: [
        {
          key: '/review',
          icon: <AuditOutlined />,
          label: <Link to="/review">{t('nav.review')}</Link>,
        },
        ...(hasRole('tenant-admin', 'platform-admin', 'auditor')
          ? [
              {
                key: '/showback',
                icon: <FundOutlined />,
                label: <Link to="/showback">{t('nav.showback')}</Link>,
              },
            ]
          : []),
        {
          key: '/tasks',
          icon: <UnorderedListOutlined />,
          label: <Link to="/tasks">{t('nav.tasks')}</Link>,
        },
        {
          key: '/subscriptions',
          icon: <CalendarOutlined />,
          label: <Link to="/subscriptions">{t('nav.subscriptions')}</Link>,
        },
        {
          key: '/dashboard',
          icon: <DashboardOutlined />,
          label: <Link to="/dashboard">{t('nav.dashboard')}</Link>,
        },
        {
          key: '/usage',
          icon: <BarChartOutlined />,
          label: <Link to="/usage">{t('nav.usage')}</Link>,
        },
      ],
    },
    {
      type: 'group',
      key: 'connect',
      label: groupLabel(t('nav.group.connect')),
      children: [
        {
          key: '/credentials',
          icon: <KeyOutlined />,
          label: <Link to="/credentials">{t('nav.credentials')}</Link>,
        },
        {
          key: '/mcp',
          icon: <ApiOutlined />,
          label: <Link to="/mcp">{t('nav.mcp')}</Link>,
        },
        {
          key: '/settings/api-keys',
          icon: <SafetyCertificateOutlined />,
          label: <Link to="/settings/api-keys">{t('nav.apiKeys')}</Link>,
        },
        {
          key: '/api-docs',
          icon: <FileTextOutlined />,
          label: <Link to="/api-docs">{t('nav.apiDocs')}</Link>,
        },
        {
          key: '/notifications',
          icon: <BellOutlined />,
          label: <Link to="/notifications">{t('nav.notifications')}</Link>,
        },
      ],
    },
    ...(governanceItems.length > 0
      ? [
          {
            type: 'group' as const,
            key: 'governance',
            label: groupLabel(t('nav.group.governance')),
            children: governanceItems,
          },
        ]
      : []),
  ];

  return (
    <Layout.Sider
      className="app-sider"
      collapsible
      collapsed={collapsed}
      onCollapse={onCollapse}
      width={224}
      theme="dark"
      breakpoint="lg"
      aria-label={t('nav.aria')}
    >
      <Link to="/review" className="app-brand" aria-label={t('app.shortName')}>
        <BrandMark />
        {!collapsed ? (
          <span className="app-brand__text">
            <span className="app-brand__name">TidalAgent</span>
            <span className="app-brand__tagline">Tide Console</span>
          </span>
        ) : null}
      </Link>
      <Menu
        theme="dark"
        mode="inline"
        selectedKeys={[selectedKey(location.pathname)]}
        items={items}
        style={{ flex: 1, overflowY: 'auto', paddingBottom: 24 }}
      />
    </Layout.Sider>
  );
}