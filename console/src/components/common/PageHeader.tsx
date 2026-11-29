import { useId, type ReactNode } from 'react';

export interface PageHeaderProps {
  title: string;
  subtitle?: ReactNode;
  actions?: ReactNode;
  /** 顶级页用 h1；管理台子页用 h2，避免与父页层级冲突。 */
  level?: 1 | 2;
}

/**
 * 统一页面头部：标题/副标题/操作区使用同一间距与对齐规则，
 * 替换 17 处各自复制的标题块（P2-7）。
 */
export function PageHeader({ title, subtitle, actions, level = 1 }: PageHeaderProps) {
  const reactId = useId();
  const titleId = `page-title-${reactId.replace(/:/g, '')}`;
  const TitleTag = level === 2 ? 'h2' : 'h1';

  return (
    <header className="page-header" data-testid="page-header">
      <div className="page-header__text">
        <TitleTag id={titleId} className={`page-header__title page-header__title--h${level}`}>
          {title}
        </TitleTag>
        {subtitle ? <p className="page-header__subtitle">{subtitle}</p> : null}
      </div>
      {actions ? <div className="page-header__actions">{actions}</div> : null}
    </header>
  );
}