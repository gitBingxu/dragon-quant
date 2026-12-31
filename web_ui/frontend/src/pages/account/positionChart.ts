// 单票 BS 图共享几何/刻度工具（纯函数，无 React 依赖）。
import type {
  PositionChartDailyBar,
  PositionChartIntradayBar,
  PositionChartIntradayAveragePoint,
  PositionChartPreviousClose,
} from "../../api/account";

export const SHANGHAI_TZ = "Asia/Shanghai";
export const SESSION_MINUTES = 240;

const shanghaiTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: SHANGHAI_TZ,
  hour12: false,
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});

export interface ShanghaiClock {
  hour: number;
  minute: number;
  second: number;
  millisecond: number;
}

/** 以 Asia/Shanghai 解析毫秒时间戳，避免浏览器本地时区偏移。 */
export function shanghaiClock(timestampMs: number): ShanghaiClock {
  const parts = shanghaiTime.formatToParts(new Date(timestampMs));
  const pick = (kind: string): number => {
    const found = parts.find((part) => part.type === kind);
    return found ? Number(found.value) : 0;
  };
  return {
    hour: pick("hour") === 24 ? 0 : pick("hour"),
    minute: pick("minute"),
    second: pick("second"),
    millisecond: ((Math.trunc(timestampMs) % 1000) + 1000) % 1000,
  };
}

/** 09:30–11:30 / 13:00–15:00 压缩午休后的会话分钟（0–240）。 */
export function sessionMinuteOfTimestamp(timestampMs: number): number {
  const clock = shanghaiClock(timestampMs);
  const minute =
    clock.hour * 60 + clock.minute + clock.second / 60 + clock.millisecond / 60000;
  if (minute <= 11 * 60 + 30) {
    return clamp(minute - (9 * 60 + 30), 0, 120);
  }
  if (minute < 13 * 60) {
    return 120;
  }
  return clamp(120 + (minute - 13 * 60), 120, SESSION_MINUTES);
}

export function formatShanghaiHm(timestampMs: number): string {
  const clock = shanghaiClock(timestampMs);
  return `${String(clock.hour).padStart(2, "0")}:${String(clock.minute).padStart(2, "0")}`;
}

export function formatShanghaiHms(timestampMs: number): string {
  const clock = shanghaiClock(timestampMs);
  const base = `${String(clock.hour).padStart(2, "0")}:${String(clock.minute).padStart(2, "0")}:${String(clock.second).padStart(2, "0")}`;
  return clock.millisecond ? `${base}.${String(clock.millisecond).padStart(3, "0")}` : base;
}

export function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

export interface PlotRect {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export interface ChartMetrics {
  compact: boolean;
  tickFont: number;
  markerRadius: number;
  markerFont: number;
  markerStep: number;
}

export function chartMetrics(width: number): ChartMetrics {
  const compact = width < 520;
  return {
    compact,
    tickFont: compact ? 10.5 : 12,
    markerRadius: compact ? 8.5 : 9.5,
    markerFont: compact ? 10.5 : 11.5,
    markerStep: compact ? 16 : 20,
  };
}

export interface DailyChartGeometry {
  width: number;
  height: number;
  price: PlotRect;
  dateAxisY: number;
  metrics: ChartMetrics;
}

/** 日K无成交量副图；按真实像素宽度出图（viewBox 与容器等宽）。 */
export function dailyChartGeometry(width = 920, height = 228): DailyChartGeometry {
  const metrics = chartMetrics(width);
  const compact = metrics.compact;
  const left = compact ? 8 : 24;
  const right = width - (compact ? 52 : 64);
  const priceTop = compact ? 10 : 12;
  const priceBottom = height - (compact ? 24 : 26);
  return {
    width,
    height,
    price: { left, right, top: priceTop, bottom: priceBottom },
    dateAxisY: height - (compact ? 6 : 7),
    metrics,
  };
}

export function indexToX(
  index: number,
  count: number,
  rect: PlotRect,
  pad = 18
): number {
  if (count <= 1) return (rect.left + rect.right) / 2;
  const innerLeft = rect.left + pad;
  const innerRight = rect.right - pad;
  return innerLeft + ((innerRight - innerLeft) * index) / (count - 1);
}

export function nearestIndexForX(
  x: number,
  count: number,
  rect: PlotRect,
  pad = 18
): number {
  if (count <= 1) return 0;
  const innerLeft = rect.left + pad;
  const innerRight = rect.right - pad;
  const ratio = clamp((x - innerLeft) / (innerRight - innerLeft), 0, 1);
  return Math.round(ratio * (count - 1));
}

export interface ValueScale {
  min: number;
  max: number;
}

/** 日K价格域包含蜡烛高低与可用 MA 值（不混入实际成交价标记）。 */
export function buildDailyValueScale(
  bars: Array<
    Pick<PositionChartDailyBar, "high" | "low" | "ma5" | "ma10" | "ma60">
  >
): ValueScale {
  let min = Infinity;
  let max = -Infinity;
  const include = (value: number | null | undefined) => {
    if (value == null || !Number.isFinite(value)) return;
    min = Math.min(min, value);
    max = Math.max(max, value);
  };
  for (const bar of bars) {
    include(bar.low);
    include(bar.high);
    include(bar.ma5);
    include(bar.ma10);
    include(bar.ma60);
  }
  if (!Number.isFinite(min) || !Number.isFinite(max)) return { min: 0, max: 1 };
  if (min === max) {
    const pad = Math.max(Math.abs(min) * 0.02, 0.01);
    return { min: min - pad, max: max + pad };
  }
  const pad = (max - min) * 0.12;
  return { min: min - pad, max: max + pad };
}

export function priceToY(value: number, scale: ValueScale, rect: PlotRect): number {
  const ratio = (value - scale.min) / (scale.max - scale.min || 1);
  return rect.bottom - ratio * (rect.bottom - rect.top);
}

export function nicePriceTicks(scale: ValueScale, count = 4): number[] {
  const span = scale.max - scale.min;
  if (!(span > 0)) return [scale.min];
  const ticks: number[] = [];
  for (let index = 0; index <= count; index += 1) {
    ticks.push(scale.min + (span * index) / count);
  }
  return ticks;
}

export interface IntradayChartGeometry {
  width: number;
  height: number;
  price: PlotRect;
  volume: PlotRect;
  timeAxisY: number;
  metrics: ChartMetrics;
}

export function intradayChartGeometry(width = 920, height = 200): IntradayChartGeometry {
  const metrics = chartMetrics(width);
  const compact = metrics.compact;
  const sideMargin = compact ? 38 : 48;
  const left = sideMargin;
  const right = width - sideMargin;
  const priceTop = compact ? 10 : 12;
  const priceBottom = Math.round(height * 0.62);
  const volumeTop = priceBottom + (compact ? 12 : 14);
  const volumeBottom = height - (compact ? 22 : 24);
  return {
    width,
    height,
    price: { left, right, top: priceTop, bottom: priceBottom },
    volume: { left, right, top: volumeTop, bottom: volumeBottom },
    timeAxisY: height - (compact ? 6 : 7),
    metrics,
  };
}

export function sessionMinuteToX(
  minute: number,
  rect: PlotRect,
  pad = 16
): number {
  const ratio = clamp(minute, 0, SESSION_MINUTES) / SESSION_MINUTES;
  return rect.left + pad + ratio * (rect.right - rect.left - pad * 2);
}

export function intradayTimestampToX(
  timestampMs: number,
  rect: PlotRect,
  pad = 16
): number {
  return sessionMinuteToX(sessionMinuteOfTimestamp(timestampMs), rect, pad);
}

export const INTRADAY_TIME_TICKS: Array<{ minute: number; label: string }> = [
  { minute: 0, label: "09:30" },
  { minute: 60, label: "10:30" },
  { minute: 120, label: "11:30 / 13:00" },
  { minute: 180, label: "14:00" },
  { minute: 240, label: "15:00" },
];

export interface IntradayScale extends ValueScale {
  baseline: number | null;
  maxAbs: number | null;
}

/** 5分图价格域：有有效前收时以它为中心左右对称（覆盖观察价），无前收仅覆盖价格。 */
export function buildIntradayScale(
  bars: PositionChartIntradayBar[],
  averagePoints: PositionChartIntradayAveragePoint[],
  previousClose: PositionChartPreviousClose | null | undefined,
  extraPrices: Array<number | null | undefined> = []
): IntradayScale {
  let min = Infinity;
  let max = -Infinity;
  const include = (value: number | null | undefined) => {
    if (value == null || !Number.isFinite(value)) return;
    min = Math.min(min, value);
    max = Math.max(max, value);
  };
  for (const bar of bars) {
    include(bar.low);
    include(bar.high);
    include(bar.close);
  }
  for (const point of averagePoints) include(point.value);
  for (const value of extraPrices) include(value);
  const baselineCandidate = previousClose?.value;
  if (
    baselineCandidate != null &&
    Number.isFinite(baselineCandidate) &&
    baselineCandidate > 0
  ) {
    const baseline = baselineCandidate;
    let maxAbs = 0;
    for (const value of [min, max]) {
      if (Number.isFinite(value)) maxAbs = Math.max(maxAbs, Math.abs(value - baseline));
    }
    if (!(maxAbs > 0)) maxAbs = Math.max(baseline * 0.01, 0.01);
    const padded = maxAbs * 1.08;
    return {
      min: baseline - padded,
      max: baseline + padded,
      baseline,
      maxAbs: padded,
    };
  }
  if (!Number.isFinite(min) || !Number.isFinite(max)) {
    return { min: 0, max: 1, baseline: null, maxAbs: null };
  }
  if (min === max) {
    const pad = Math.max(Math.abs(min) * 0.02, 0.01);
    return { min: min - pad, max: max + pad, baseline: null, maxAbs: null };
  }
  const pad = (max - min) * 0.1;
  return { min: min - pad, max: max + pad, baseline: null, maxAbs: null };
}

export function intradayAxisTicks(scale: IntradayScale): number[] {
  if (scale.baseline != null && scale.maxAbs != null) {
    return [-1, -0.5, 0, 0.5, 1].map(
      (fraction) => scale.baseline! + scale.maxAbs! * fraction
    );
  }
  return nicePriceTicks(scale, 4);
}

export function formatSignedPct(value: number): string {
  if (!Number.isFinite(value)) return "—";
  const fixed = Math.abs(value).toFixed(2);
  if (Number(fixed) === 0) return "0.00%";
  return `${value > 0 ? "+" : "-"}${fixed}%`;
}

export function intradayPctForPrice(
  price: number,
  previousClose: PositionChartPreviousClose | null | undefined
): number | null {
  const baseline = previousClose?.value;
  if (baseline == null || !Number.isFinite(baseline) || baseline <= 0) return null;
  return ((price / baseline) - 1) * 100;
}

/** 在折线点序列（x 单调递增）上按 x 取线性插值；边界取端点，不发明 tick。 */
export function interpolateLinePrice(
  points: Array<{ x: number; price: number }>,
  x: number
): number | null {
  if (points.length === 0) return null;
  if (x <= points[0].x) return points[0].price;
  if (x >= points[points.length - 1].x) return points[points.length - 1].price;
  for (let index = 1; index < points.length; index += 1) {
    const prev = points[index - 1];
    const next = points[index];
    if (x <= next.x) {
      const span = next.x - prev.x;
      if (span <= 0) return next.price;
      const ratio = (x - prev.x) / span;
      return prev.price + (next.price - prev.price) * ratio;
    }
  }
  return points[points.length - 1].price;
}

export function volumeBarColor(open: number, close: number): string {
  return close >= open ? "var(--color-up)" : "var(--color-down)";
}
