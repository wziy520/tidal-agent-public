import { Navigate } from 'react-router-dom';
import { useAuth } from '../auth/useAuth';

export default function AdminIndexRedirect() {
  const { hasRole } = useAuth();
  if (hasRole('tenant-admin', 'platform-admin')) return <Navigate to="/admin/tenants" replace />;
  if (hasRole('auditor')) return <Navigate to="/admin/audit" replace />;
  return null;
}