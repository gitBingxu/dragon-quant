import type { AccountBenchmarkPoint, AccountSnapshot } from "../api/account";

// 图表几何纯函数（零 React 依赖）。上下两块共享 x 轴：
// 上：总权益 vs 上证；下：回撤（绿）。绝不做双 y 轴。

export const CHART_HEIGHT = 300;
export const MIN_CHART_WIDTH = 420;

export interface PaneRect {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export interface ChartGeometry {
  width: number;
  height: number;
  equity: PaneRect;
  drawdown: PaneRect;
}

export type SegmentTone = "up" | "down" | "flat";

export interface EquitySegment {
  path: string;
  tone: SegmentTone;
}

export interface EquityColorStop {
  offset: number;
  tone: SegmentTone;
}

export interface ChartPoint {
  index: number;
  x: number;
  equityY: number;
  benchmarkY: number | null;
  drawdownY: number | null;
  data: AccountSnapshot;
  benchmark: AccountBenchmarkPoint | null;
  /** 同一首个快照权益起算的账户累计收益；仅用于与归一基准同起点对比。 */
  sameStartReturnPct: number | null;
  relativeToBenchmarkPct: number | null;
}

export interface BuiltChart {
  points: ChartPoint[];
  equityPath: string;
  equitySegments: EquitySegment[];
  equityColorStops: EquityColorStop[];
  benchmarkPath: string;
  equityArea: string;
  drawdownPath: string;
  drawdownArea: string;
  equityTicks: Array<{ value: number; y: number }>;
  drawdownTicks: Array<{ value: number; y: number }>;
  dateTicks: Array<{ x: number; label: string }>;
  last: ChartPoint | null;
}

export function chartGeometry(containerWidth: number): ChartGeometry {
  const width = Math.max(Math.floor(containerWidth || 0), MIN_CHART_WIDTH);
  const right = Math.max(200, width - 86);
  return {
    width,
    height: CHART_HEIGHT,
    equity: { left: 10, right, top: 12, bottom: 188 },
    drawdown: { left: 10, right, top: 226, bottom: 270 },
  };
}

export function buildEquityChart(
  data: AccountSnapshot[],
  benchmark: AccountBenchmarkPoint[],
  geom: ChartGeometry
): BuiltChart {
  const benchmarkByDate = new Map(benchmark.map((b) => [b.trade_date, b]));
  const points = data.map((d, i) => ({
    data: d,
    benchmark: benchmarkByDate.get(d.trade_date) ?? null,
    index: i,
  }));
  const xFor = (i: number) =>
    geom.equity.left +
    (points.length <= 1
      ? 0
      : (i / (points.length - 1)) * (geom.equity.right - geom.equity.left));

  const equityValues = points.flatMap((p) => {
    const values = [p.data.total_equity];
    if (p.benchmark) values.push(p.benchmark.total_equity);
    return values;
  });
  const eqMinRaw = equityValues.length ? Math.min(...equityValues) : 0;
  const eqMaxRaw = equityValues.length ? Math.max(...equityValues) : 1;
  const eqSpan = eqMaxRaw - eqMinRaw || Math.max(eqMaxRaw * 0.02, 1);
  const eqMin = eqMinRaw - eqSpan * 0.12;
  const eqMax = eqMaxRaw + eqSpan * 0.12;

  const drawdownValues = points
    .map((p) => finiteNumber(p.data.drawdown))
    .filter((value): value is number => value != null)
    .map((value) => Math.min(value, 0));
  const ddMin = Math.min(...drawdownValues, -0.5);
  const ddMax = 0;

  const firstEquity = finiteNumber(points[0]?.data.total_equity);
  const chartPoints: ChartPoint[] = points.map((p) => {
    const ddRaw = finiteNumber(p.data.drawdown);
    const equityRaw = finiteNumber(p.data.total_equity);
    const sameStartReturnPct =
      firstEquity != null && firstEquity > 0 && equityRaw != null
        ? (equityRaw / firstEquity - 1) * 100
        : null;
    const benchCum = finiteNumber(p.benchmark?.cumulative_return);
    return {
      index: p.index,
      x: xFor(p.index),
      equityY: scale(p.data.total_equity, eqMin, eqMax, geom.equity),
      benchmarkY: p.benchmark
        ? scale(p.benchmark.total_equity, eqMin, eqMax, geom.equity)
        : null,
      drawdownY:
        ddRaw == null ? null : scale(Math.min(ddRaw, 0), ddMin, ddMax, geom.drawdown),
      data: p.data,
      benchmark: p.benchmark,
      sameStartReturnPct,
      relativeToBenchmarkPct:
        sameStartReturnPct != null && benchCum != null
          ? sameStartReturnPct - benchCum
          : null,
    };
  });
  const drawdownPoints = chartPoints.filter(
    (point): point is ChartPoint & { drawdownY: number } =>
      point.drawdownY != null
  );

  return {
    points: chartPoints,
    equityPath: linePath(chartPoints, "equityY"),
    // 保留相邻日涨跌分段数据供兼容。
    equitySegments: chartPoints.slice(1).map((point, index) => {
      const previous = chartPoints[index];
      const delta = point.data.total_equity - previous.data.total_equity;
      const tone: SegmentTone = delta > 0 ? "up" : delta < 0 ? "down" : "flat";
      return {
        path: `M ${previous.x.toFixed(1)} ${previous.equityY.toFixed(1)} L ${point.x.toFixed(
          1
        )} ${point.equityY.toFixed(1)}`,
        tone,
      };
    }),
    equityColorStops: equityColorStops(chartPoints),
    benchmarkPath: optionalLinePath(chartPoints, "benchmarkY"),
    equityArea: areaPath(chartPoints, "equityY", geom.equity.bottom),
    drawdownPath: drawdownPoints.length
      ? linePath(drawdownPoints, "drawdownY")
      : "",
    drawdownArea: drawdownPoints.length
      ? areaPath(drawdownPoints, "drawdownY", geom.drawdown.top)
      : "",
    equityTicks: ticks(eqMin, eqMax, 4).map((value) => ({
      value,
      y: scale(value, eqMin, eqMax, geom.equity),
    })),
    drawdownTicks: [ddMax, ddMin / 2, ddMin].map((value) => ({
      value,
      y: scale(value, ddMin, ddMax, geom.drawdown),
    })),
    dateTicks: dateTicks(chartPoints, geom),
    last: chartPoints[chartPoints.length - 1] ?? null,
  };
}

export function returnTone(value: number | null): SegmentTone {
  if (value == null || !Number.isFinite(value)) return "flat";
  return value > 0 ? "up" : value < 0 ? "down" : "flat";
}

/** 沿 x 轴按原批次累计收益着色，相邻快照异号时在插值零点硬切换。 */
function equityColorStops(points: ChartPoint[]): EquityColorStop[] {
  const returns = points.map((point) => finiteNumber(point.data.cumulative_return));
  if (returns.length <= 1) {
    const tone = returnTone(returns[0] ?? null);
    return [{ offset: 0, tone }, { offset: 1, tone }];
  }

  const stops: EquityColorStop[] = [];
  const lastIndex = returns.length - 1;
  for (let index = 0; index < lastIndex; index++) {
    const start = returns[index];
    const end = returns[index + 1];
    const startTone = returnTone(start);
    const endTone = returnTone(end);
    const left = index / lastIndex;
    const right = (index + 1) / lastIndex;

    if (start == null || end == null) {
      stops.push({ offset: left, tone: "flat" }, { offset: right, tone: "flat" });
    } else if (start * end < 0) {
      const zero = left + (right - left) * Math.abs(start) / (Math.abs(start) + Math.abs(end));
      stops.push(
        { offset: left, tone: startTone },
        { offset: zero, tone: startTone },
        { offset: zero, tone: endTone },
        { offset: right, tone: endTone }
      );
    } else {
      const tone = start === 0 ? endTone : startTone;
      stops.push({ offset: left, tone }, { offset: right, tone });
    }
  }
  return stops;
}

function finiteNumber(value: unknown): number | null {
  if (value == null || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function scale(
  value: number,
  min: number,
  max: number,
  rect: PaneRect
): number {
  const span = max - min || 1;
  return rect.bottom - ((value - min) / span) * (rect.bottom - rect.top);
}

export function linePath(
  points: Array<ChartPoint | (ChartPoint & { drawdownY: number })>,
  key: "equityY" | "drawdownY"
): string {
  if (!points.length) return "";
  return points
    .map((p, i) => {
      const raw = p[key];
      const y = raw == null ? 0 : raw;
      return `${i === 0 ? "M" : "L"} ${p.x.toFixed(1)} ${y.toFixed(1)}`;
    })
    .join(" ");
}

export function optionalLinePath(
  points: ChartPoint[],
  key: "benchmarkY" | "drawdownY"
): string {
  let path = "";
  let open = false;
  for (const point of points) {
    const y = point[key];
    if (y == null) {
      open = false;
      continue;
    }
    path += `${open ? " L" : " M"} ${point.x.toFixed(1)} ${y.toFixed(1)}`;
    open = true;
  }
  return path.trim();
}

function areaPath(points: ChartPoint[], key: "equityY" | "drawdownY", baseY: number) {
  if (!points.length) return "";
  const first = points[0];
  const last = points[points.length - 1];
  return `${linePath(points, key)} L ${last.x.toFixed(1)} ${baseY} L ${first.x.toFixed(
    1
  )} ${baseY} Z`;
}

function ticks(min: number, max: number, count: number): number[] {
  if (count <= 1) return [min];
  const step = (max - min) / (count - 1);
  return Array.from({ length: count }, (_, i) => min + step * i);
}

function dateTicks(
  points: ChartPoint[],
  geom: ChartGeometry
): Array<{ x: number; label: string }> {
  if (!points.length) return [];
  const span = geom.equity.right - geom.equity.left;
  const count = Math.min(
    Math.max(Math.floor(span / 130), 2),
    7,
    points.length
  );
  return Array.from({ length: count }, (_, i) => {
    const idx =
      count === 1 ? 0 : Math.round((i / (count - 1)) * (points.length - 1));
    const point = points[idx];
    return { x: point.x, label: point.data.trade_date.slice(5) };
  });
}

export function nearestIndex(points: ChartPoint[], x: number): number {
  if (!points.length) return 0;
  let best = 0;
  let bestDistance = Infinity;
  for (const point of points) {
    const distance = Math.abs(point.x - x);
    if (distance < bestDistance) {
      bestDistance = distance;
      best = point.index;
    }
  }
  return best;
}
