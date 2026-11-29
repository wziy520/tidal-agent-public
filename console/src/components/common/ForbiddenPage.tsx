import { Result } from 'antd';
import { ROLE_META, type Role } from '../../api/types';
import { t } from '../../i18n';

export interface ForbiddenPageProps {
  required: Role[];
  current: Role;
}

/** 403 文案只暴露当前角色，不泄露存在哪些菜单/资源（05-console §7）。 */
export function ForbiddenPage({ required, current }: ForbiddenPageProps) {
  return (
    <Result
      status="403"
      title={t('forbidden.title')}
      subTitle={t('forbidden.description', { role: ROLE_META[current].label })}
      data-required-roles={required.join(',')}
    />
  );
}