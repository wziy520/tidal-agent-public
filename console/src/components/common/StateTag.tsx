import { Tooltip } from 'antd';
import { STATE_META, type TaskState } from '../../api/types';
import { PresetMetaTag } from './MetaTag';

export interface StateTagProps {
  state: TaskState;
  showHint?: boolean;
}

export function StateTag({ state, showHint = false }: StateTagProps) {
  const meta = STATE_META[state];
  const tag = (
    <PresetMetaTag color={meta.color} title={meta.hint}>
      <span data-state={state}>{meta.label}</span>
    </PresetMetaTag>
  );
  if (!showHint) return tag;
  return <Tooltip title={meta.hint}>{tag}</Tooltip>;
}