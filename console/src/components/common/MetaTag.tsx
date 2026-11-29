import type { ReactNode } from 'react';
import { Tag } from 'antd';
import { TONE_STYLES, toneFromPreset, type StatusTone } from '../../styles/tokens';

export interface MetaTagProps {
  tone?: StatusTone;
  children: ReactNode;
  title?: string;
  'data-testid'?: string;
}

/**
 * 高对比状态徽标：前景/背景对均 ≥ 4.5:1，替代 antd 预设浅色 Tag。
 * 预设色名通过 toneFromPreset 映射，既有元数据无需改动。
 */
export function MetaTag({ tone = 'neutral', children, title, 'data-testid': testId }: MetaTagProps) {
  return (
    <Tag
      data-tone={tone}
      data-testid={testId}
      title={title}
      style={{ ...TONE_STYLES[tone], marginInlineEnd: 0 }}
    >
      {children}
    </Tag>
  );
}

export interface PresetMetaTagProps {
  color: string | undefined;
  children: ReactNode;
  title?: string;
}

/** 直接消费 antd 预设色名的标签（任务状态、凭据、结算、MCP 元数据）。 */
export function PresetMetaTag({ color, children, title }: PresetMetaTagProps) {
  return (
    <MetaTag tone={toneFromPreset(color)} title={title}>
      {children}
    </MetaTag>
  );
}