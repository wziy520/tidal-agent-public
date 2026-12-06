/**
 * WCAG 2.1 对比度工具：只接受十六进制或 rgb/rgba 颜色。
 * 半透明前景会先与背景（默认白底）合成，保证徽标/次级文本的实测值可比。
 */

export interface Rgba {
  r: number;
  g: number;
  b: number;
  a: number;
}

const HEX_PATTERN = /^#([0-9a-f]{3,8})$/i;
const RGB_PATTERN = /^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*(?:,\s*([\d.]+)\s*)?\)$/i;

function expandHex(hex: string): string {
  const value = hex.slice(1);
  if (value.length === 3 || value.length === 4) {
    return value
      .split('')
      .map((char) => `${char}${char}`)
      .join('');
  }
  return value;
}

export function parseColor(input: string): Rgba {
  const value = input.trim();
  const hexMatch = HEX_PATTERN.exec(value);
  if (hexMatch) {
    const hex = expandHex(value);
    if (hex.length !== 6 && hex.length !== 8) {
      throw new Error(`Unsupported hex color: ${input}`);
    }
    const r = Number.parseInt(hex.slice(0, 2), 16);
    const g = Number.parseInt(hex.slice(2, 4), 16);
    const b = Number.parseInt(hex.slice(4, 6), 16);
    const a = hex.length === 8 ? Number.parseInt(hex.slice(6, 8), 16) / 255 : 1;
    return { r, g, b, a };
  }
  const rgbMatch = RGB_PATTERN.exec(value);
  if (rgbMatch) {
    return {
      r: Number(rgbMatch[1]),
      g: Number(rgbMatch[2]),
      b: Number(rgbMatch[3]),
      a: rgbMatch[4] === undefined ? 1 : Number(rgbMatch[4]),
    };
  }
  throw new Error(`Unable to parse color: ${input}`);
}

function composite(foreground: Rgba, background: Rgba): Rgba {
  const alpha = foreground.a + background.a * (1 - foreground.a);
  if (alpha === 0) return { r: 255, g: 255, b: 255, a: 1 };
  const channel = (front: number, back: number): number =>
    (front * foreground.a + back * background.a * (1 - foreground.a)) / alpha;
  return {
    r: channel(foreground.r, background.r),
    g: channel(foreground.g, background.g),
    b: channel(foreground.b, background.b),
    a: alpha,
  };
}

function relativeLuminance(color: Rgba): number {
  const [r, g, b] = [color.r, color.g, color.b].map((channel) => {
    const normalized = channel / 255;
    return normalized <= 0.03928
      ? normalized / 12.92
      : ((normalized + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

/** 将半透明颜色合成到给定背景上（默认白色）。 */
export function flattenColor(input: string, backdrop = '#ffffff'): Rgba {
  return composite(parseColor(input), parseColor(backdrop));
}

export function contrastRatio(foreground: string, background = '#ffffff'): number {
  const base = flattenColor(background);
  const front = composite(parseColor(foreground), base);
  const lighter = Math.max(relativeLuminance(front), relativeLuminance(base));
  const darker = Math.min(relativeLuminance(front), relativeLuminance(base));
  return (lighter + 0.05) / (darker + 0.05);
}

export const MIN_AA_CONTRAST = 4.5;