import { Tag, Tooltip } from 'antd';
import { RISK_META, type RiskLevel } from '../../api/reviewTypes';
import { t } from '../../i18n';

export interface RiskBadgeProps {
  level: RiskLevel;
}

/** 风险徽标；前景/背景对比度均 ≥ 4.5:1（WCAG AA，P0-1）。 */
export function RiskBadge({ level }: RiskBadgeProps) {
  const meta = RISK_META[level];
  return (
    <Tooltip title={t(`reviewRisk.${level}.detail`)}>
      <Tag
        data-testid={`risk-badge-${level}`}
        style={{
          marginInlineEnd: 0,
          color: meta.fg,
          backgroundColor: meta.bg,
          borderColor: meta.fg,
          fontWeight: 600,
        }}
      >
        {meta.label}
      </Tag>
    </Tooltip>
  );
}