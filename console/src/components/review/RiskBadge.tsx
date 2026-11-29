import { Tag, Tooltip } from 'antd';
import { RISK_META, type RiskLevel } from '../../api/reviewTypes';

const RISK_HINT: Record<RiskLevel, string> = {
  high: '高风险：涉及核心链路或安全边界，建议人工逐行复核',
  medium: '中风险：存在行为变化，需确认影响面',
  low: '低风险：增量小、可自动校验',
};

export interface RiskBadgeProps {
  level: RiskLevel;
}

/** 风险徽标；前景/背景对比度均 ≥ 4.5:1（WCAG AA，P0-1）。 */
export function RiskBadge({ level }: RiskBadgeProps) {
  const meta = RISK_META[level];
  return (
    <Tooltip title={RISK_HINT[level]}>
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