// 账户图表配色（与 styles.css token 对齐）。
// 账户权益按原批次累计收益红涨绿跌；基准为灰色虚线，回撤独立使用绿色面积图。
import type { SegmentTone } from "../../lib/chart";

export const BENCH_COLOR = "var(--color-ink-3)";
export const BENCH_DASH = "6 4";
export const DD_COLOR = "var(--color-down)";
export const GRID = "var(--color-hairline)";
export const AXIS = "var(--color-hairline-2)";

export function segmentColor(tone: SegmentTone): string {
  if (tone === "up") return "var(--color-up)";
  if (tone === "down") return "var(--color-down)";
  return "var(--color-ink-3)";
}
