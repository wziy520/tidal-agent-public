import type { McpToolCall } from '../../api/types';
import type { WizardMcpToolFormValue } from './wizardTypes';

export type ArgsParseResult =
  | { ok: true; args: Record<string, unknown> }
  | { ok: false };

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** 解析工具参数 JSON：空串视为 {}，数组/标量均拒绝。 */
export function parseArgsJson(raw: string | undefined): ArgsParseResult {
  const text = (raw ?? '').trim();
  if (!text) return { ok: true, args: {} };
  try {
    const parsed: unknown = JSON.parse(text);
    return isPlainObject(parsed) ? { ok: true, args: parsed } : { ok: false };
  } catch {
    return { ok: false };
  }
}

/**
 * 把向导草稿收敛为 Task.params.mcp_tools。
 * 任一 args 非法即返回 null（调用方必须提示错误，绝不静默丢弃）。
 */
export function buildMcpToolCalls(
  values: WizardMcpToolFormValue[] | undefined,
): McpToolCall[] | null {
  const calls: McpToolCall[] = [];
  for (const value of values ?? []) {
    const parsed = parseArgsJson(value.args_json);
    if (!parsed.ok) return null;
    calls.push({
      connector_id: value.connector_id,
      tool: value.tool,
      args: parsed.args,
    });
  }
  return calls;
}