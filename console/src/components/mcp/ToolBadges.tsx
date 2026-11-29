import { Space, Tooltip } from 'antd';
import {
  MCP_TOOL_LEVEL_META,
  TOOL_PIN_META,
  type McpToolInfo,
  type McpToolLevel,
  type ToolPinnedStatus,
} from '../../api/types';
import { MetaTag, PresetMetaTag } from '../common/MetaTag';

export function ToolLevelTag({ level }: { level: McpToolLevel }) {
  const meta = MCP_TOOL_LEVEL_META[level];
  return (
    <Tooltip title={meta.hint}>
      <span>
        <PresetMetaTag color={meta.color}>{meta.label}</PresetMetaTag>
      </span>
    </Tooltip>
  );
}

export function ToolPinnedBadge({ status }: { status: ToolPinnedStatus }) {
  const meta = TOOL_PIN_META[status];
  return (
    <Tooltip title={meta.hint}>
      <span>
        <PresetMetaTag color={meta.color}>{meta.label}</PresetMetaTag>
      </span>
    </Tooltip>
  );
}

export function ToolBadges({ tool }: { tool: McpToolInfo }) {
  return (
    <Space size={4} wrap>
      <MetaTag tone="info">{tool.name}</MetaTag>
      <ToolLevelTag level={tool.level} />
      <ToolPinnedBadge status={tool.pinned_status} />
    </Space>
  );
}