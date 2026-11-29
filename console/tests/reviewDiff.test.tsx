import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { DiffPreview } from '../src/components/review/DiffPreview';

const DIFF = [
  'diff --git a/src/payments/callback.py b/src/payments/callback.py',
  '@@ -42,6 +42,8 @@ def handle_callback(event):',
  '-    lock = acquire(event.id)',
  '+    lock = acquire(event.id, timeout=5)',
  '+    if lock is None:',
  '     return lock',
].join('\n');

function lines(kind: string): HTMLElement[] {
  return screen
    .getAllByTestId('diff-line')
    .filter((node) => node.getAttribute('data-kind') === kind);
}

describe('审核 diff 预览（P1-7）', () => {
  it('使用等宽字体并区分 + / - 行颜色', () => {
    render(<DiffPreview content={DIFF} ariaLabel="diff 预览" />);

    const preview = screen.getByTestId('diff-preview');
    expect(preview.style.fontFamily.toLowerCase()).toContain('monospace');

    const added = lines('add');
    const removed = lines('del');
    expect(added).toHaveLength(2);
    expect(removed).toHaveLength(1);
    expect(added[0].textContent).toContain('timeout=5');
    expect(removed[0].textContent).toContain('acquire(event.id)');
    expect(added[0].style.backgroundColor).not.toBe('');
    expect(removed[0].style.backgroundColor).not.toBe('');
    expect(added[0].style.backgroundColor).not.toBe(
      removed[0].style.backgroundColor,
    );
    expect(added[0].style.color).not.toBe(removed[0].style.color);
  });

  it('长 diff 可展开与收起', async () => {
    const user = userEvent.setup();
    const long = Array.from({ length: 24 }, (_, index) => `+line ${index}`);
    render(<DiffPreview content={long.join('\n')} />);

    const toggle = screen.getByRole('button', { name: '展开' });
    await user.click(toggle);
    expect(screen.getByRole('button', { name: '收起' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: '收起' }));
    expect(screen.getByRole('button', { name: '展开' })).toBeInTheDocument();
  });

  it('普通文本不误标为新增/删除行', () => {
    render(<DiffPreview content={'文档变更摘要：新增 3 个字段'} plain />);
    expect(lines('add')).toHaveLength(0);
    expect(lines('del')).toHaveLength(0);
    expect(screen.getByTestId('diff-preview').style.fontFamily.toLowerCase()).toContain(
      'monospace',
    );
  });
});