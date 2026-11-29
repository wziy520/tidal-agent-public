import { apiPatch, getPage, toastUnlessSilent } from './client';
import type { AuditEntry, Page, Tenant, TenantQuota } from './types';

export async function tenants(page = 1, limit = 20): Promise<Page<Tenant>> {
  return getPage<Tenant>('/tenants', { page, limit });
}

/** PATCH /tenants/{id}/quota（platform-admin）。 */
export async function updateQuota(tenantId: string, quota: TenantQuota): Promise<Tenant> {
  try {
    return await apiPatch<Tenant>(`/tenants/${encodeURIComponent(tenantId)}/quota`, quota);
  } catch (error) {
    toastUnlessSilent(error);
    throw error;
  }
}

export async function audit(page = 1, limit = 20): Promise<Page<AuditEntry>> {
  return getPage<AuditEntry>('/audit', { page, limit });
}