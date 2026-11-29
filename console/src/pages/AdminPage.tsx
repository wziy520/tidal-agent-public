import { Menu } from 'antd';
import { useLocation, useNavigate, useOutlet } from 'react-router-dom';
import { useAuth } from '../auth/useAuth';
import { PageHeader } from '../components/common/PageHeader';
import { t } from '../i18n';

export default function AdminPage() {
  const { hasRole } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const outlet = useOutlet();

  const items = [
    ...(hasRole('tenant-admin', 'platform-admin')
      ? [{ key: '/admin/tenants', label: t('nav.tenants') }]
      : []),
    ...(hasRole('platform-admin', 'auditor') ? [{ key: '/admin/audit', label: t('nav.audit') }] : []),
    ...(hasRole('platform-admin') ? [
      { key: '/admin/scheduling', label: t('nav.scheduling') },
    ] : []),
    ...(hasRole('platform-admin', 'auditor')
      ? [{ key: '/admin/isolation', label: t('nav.isolationAudit') }]
      : []),
  ];

  return (
    <div>
      <PageHeader title={t('admin.title')} subtitle={t('admin.subtitle')} />
      <nav aria-label={t('admin.navAria')}>
        <Menu
          mode="horizontal"
          selectedKeys={[location.pathname]}
          items={items}
          onClick={({ key }) => navigate(key)}
          style={{ marginBottom: 16 }}
        />
      </nav>
      {outlet}
    </div>
  );
}