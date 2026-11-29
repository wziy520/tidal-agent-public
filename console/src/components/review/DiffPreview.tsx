import { useMemo, useState } from 'react';
import { Button } from 'antd';
import { t } from '../../i18n';

export interface DiffPreviewProps {
  content: string;
  /** Plain text (document preview) skips +/- colouring. */
  plain?: boolean;
  maxHeight?: number;
  ariaLabel?: string;
  /** Number of lines before showing the expand toggle. */
  collapseAfter?: number;
}

export type DiffLineKind = 'add' | 'del' | 'meta' | 'context';

export interface DiffLine {
  text: string;
  kind: DiffLineKind;
}

const MONOSPACE = "ui-monospace, 'SFMono-Regular', 'JetBrains Mono', Menlo, Consolas, monospace";
const COLLAPSE_AFTER = 10;

const KIND_STYLE: Record<DiffLineKind, { color?: string; background?: string }> = {
  add: { color: '#116329', background: '#e6ffec' },
  del: { color: '#a40e26', background: '#ffebe9' },
  meta: { color: '#0550ae', background: '#f2f7fb' },
  context: {},
};

/** Classify unified-diff lines; plain text never gets +/- semantics. */
export function classifyDiffLines(content: string, plain = false): DiffLine[] {
  const rawLines = content.split('\n');
  if (plain) {
    return rawLines.map((text) => ({ text, kind: 'context' }));
  }
  const signedLines = rawLines.filter(
    (line) => /^[+-](?![+-]{2})/.test(line),
  ).length;
  const looksLikeDiff =
    signedLines >= 2 ||
    rawLines.some(
      (line) => line.startsWith('diff --git ') || line.startsWith('@@ '),
    );
  return rawLines.map((text) => {
    if (!looksLikeDiff) return { text, kind: 'context' };
    if (text.startsWith('+++') || text.startsWith('---')) {
      return { text, kind: 'meta' };
    }
    if (text.startsWith('diff --git ') || text.startsWith('@@ ')) {
      return { text, kind: 'meta' };
    }
    if (text.startsWith('+')) return { text, kind: 'add' };
    if (text.startsWith('-')) return { text, kind: 'del' };
    return { text, kind: 'context' };
  });
}

/** 等宽字体 + 行号 + +/- 着色的 diff/产物预览（P1-7）。 */
export function DiffPreview({
  content,
  plain = false,
  maxHeight = 168,
  ariaLabel,
  collapseAfter = COLLAPSE_AFTER,
}: DiffPreviewProps) {
  const [expanded, setExpanded] = useState(false);
  const lines = useMemo(() => classifyDiffLines(content, plain), [content, plain]);
  const collapsible = lines.length > collapseAfter;

  return (
    <div className="diff-preview-shell" role="region" aria-label={ariaLabel}>
      <pre
        data-testid="diff-preview"
        className="diff-preview"
        style={{
          maxHeight: expanded ? 'none' : maxHeight,
          overflow: expanded ? 'visible' : 'auto',
          fontFamily: MONOSPACE,
        }}
      >
        {lines.map((line, index) => {
          const palette = KIND_STYLE[line.kind];
          return (
            <div
              key={`${index}-${line.kind}`}
              data-testid="diff-line"
              data-kind={line.kind}
              className={`diff-line diff-line--${line.kind}`}
              style={{
                color: palette.color,
                backgroundColor: palette.background,
              }}
            >
              <span aria-hidden className="diff-line__num">
                {index + 1}
              </span>
              <span className="diff-line__text">{line.text || ' '}</span>
            </div>
          );
        })}
      </pre>
      {collapsible ? (
        <Button
          type="link"
          size="small"
          className="diff-preview__toggle"
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? t('review.diff.collapse') : t('review.diff.expand')}
        </Button>
      ) : null}
    </div>
  );
}