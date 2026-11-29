import type { ReactNode } from 'react';

/**
 * 日志 ANSI 白名单渲染：仅识别标准前景色（30–37/90–97）与 reset（0）。
 * 其余控制序列按纯文本处理；React 文本渲染天然转义 HTML，防日志注入。
 */

const ANSI_COLORS: Record<number, string> = {
  30: '#8c8c8c',
  31: '#ff7875',
  32: '#95de64',
  33: '#ffd666',
  34: '#69b1ff',
  35: '#b37feb',
  36: '#5cdbd3',
  37: '#f0f0f0',
  90: '#595959',
  91: '#ff4d4f',
  92: '#52c41a',
  93: '#faad14',
  94: '#1677ff',
  95: '#722ed1',
  96: '#13c2c2',
  97: '#ffffff',
};

const ANSI_PATTERN = /\u001b\[(\d{1,2})m/g;

export function renderAnsiLine(line: string, keyPrefix = 'line'): ReactNode[] {
  const nodes: ReactNode[] = [];
  let lastIndex = 0;
  let currentColor: string | undefined;
  let match: RegExpExecArray | null = ANSI_PATTERN.exec(line);
  let index = 0;

  const pushText = (text: string): void => {
    if (!text) return;
    index += 1;
    nodes.push(
      currentColor ? (
        <span key={`${keyPrefix}-${index}`} style={{ color: currentColor }}>
          {text}
        </span>
      ) : (
        <span key={`${keyPrefix}-${index}`}>{text}</span>
      ),
    );
  };

  while (match) {
    pushText(line.slice(lastIndex, match.index));
    const code = Number(match[1]);
    if (code === 0) currentColor = undefined;
    else if (ANSI_COLORS[code]) currentColor = ANSI_COLORS[code];
    lastIndex = match.index + match[0].length;
    match = ANSI_PATTERN.exec(line);
  }
  pushText(line.slice(lastIndex));
  return nodes;
}

export function stripAnsi(line: string): string {
  return line.replace(ANSI_PATTERN, '');
}