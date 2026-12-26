// 账户图表配色（与 styles.css token 对齐）。
// 主线：账户策略稳定蓝色；基准：灰色虚线；回撤：独立面积图（绿=下行，符合 A 股语义）。
// 涨跌语义仍由红涨绿跌数字/分段承担，不把主线做成红绿分段。
import type { SegmentTone } from "../../lib/chart";

export const EQUITY_COLOR = "var(--color-normal)";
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
