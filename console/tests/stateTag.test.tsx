import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { STATE_META, TASK_STATES } from '../src/api/types';
import { StateTag } from '../src/components/common/StateTag';

describe('状态标签与元数据（TC-05）', () => {
  it('10 个状态全部渲染中文标签', () => {
    render(
      <div>
        {TASK_STATES.map((state) => (
          <StateTag key={state} state={state} />
        ))}
      </div>,
    );
    expect(screen.getByText('草稿')).toBeInTheDocument();
    expect(screen.getByText('排队中')).toBeInTheDocument();
    expect(screen.getByText('已准入')).toBeInTheDocument();
    expect(screen.getByText('运行中')).toBeInTheDocument();
    expect(screen.getByText('已检查点')).toBeInTheDocument();
    expect(screen.getByText('被抢占')).toBeInTheDocument();
    expect(screen.getByText('成功')).toBeInTheDocument();
    expect(screen.getByText('失败')).toBeInTheDocument();
    expect(screen.getByText('已取消')).toBeInTheDocument();
    expect(screen.getByText('已过期')).toBeInTheDocument();
  });

  it('STATE_META 覆盖全部枚举且终态标记正确', () => {
    expect(Object.keys(STATE_META).sort()).toEqual([...TASK_STATES].sort());
    const terminal = TASK_STATES.filter((state) => STATE_META[state].terminal);
    expect(terminal.sort()).toEqual(['CANCELLED', 'EXPIRED', 'FAILED', 'SUCCEEDED']);
  });
});