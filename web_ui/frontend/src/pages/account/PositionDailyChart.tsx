import { useEffect, useMemo, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";
import type {
  PositionChartDailyBar,
  PositionChartDailyData,
  PositionChartQfqProvenance,
} from "../../api/account";
import { Badge } from "../../components/Badge";
import { fmtNum } from "../../lib/format";
import {
  buildDailyValueScale,
  clamp,
  dailyChartGeometry,
  indexToX,
  nearestIndexForX,
  nicePriceTicks,
  priceToY,
} from "./positionChart";
import { MarkerCompactDetail } from "./PositionMarkerList";

const MA_COLORS = {
  ma5: "var(--color-ink)",
  ma10: "var(--color-warning)",
  ma60: "var(--color-positive)",
} as const;

type MaKey = keyof typeof MA_COLORS;

export function PositionDailyChart({
  width,
  daily,
  position,
  qfq,
  onSelectDate,
}: {
  width: number;
  daily: PositionChartDailyData;
  position: { entry_date: string; exit_date: string };
  qfq: PositionChartQfqProvenance;
  onSelectDate: (date: string) => void;
}) {
  const bars = daily.bars;
  const markers = daily.markers;
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const [activeMarkerId, setActiveMarkerId] = useState<string | null>(null);
  const [hoverMarkerId, setHoverMarkerId] = useState<string | null>(null);
  const compact = width < 520;
  const geom = useMemo(
    () => dailyChartGeometry(width, compact ? 196 : 228),
    [width, compact]
  );
  const metrics = geom.metrics;
  const xPad = compact ? 12 : 18;
  const scale = useMemo(() => buildDailyValueScale(bars), [bars]);
  const markerPositions = useMemo(() => {
    const candleByDate = new Map<
      string,
      {
        x: number;
        yHigh: number;
        yLow: number;
      }
    >();
    bars.forEach((bar, index) => {
      const x = indexToX(index, bars.length, geom.price, xPad);
      candleByDate.set(bar.date, {
        x,
        yHigh: priceToY(bar.high, scale, geom.price),
        yLow: priceToY(bar.low, scale, geom.price),
      });
    });
    const groups = new Map<string, string[]>();
    for (const marker of markers) {
      const key = `${marker.date}|${marker.side}`;
      const list = groups.get(key) ?? [];
      list.push(marker.id);
      groups.set(key, list);
    }
    const groupStart = (candleX: number, count: number): number => {
      const minX = geom.price.left + 9;
      const maxX = geom.price.right - 9;
      const span = Math.max(0, count - 1) * metrics.markerStep;
      if (span >= maxX - minX) return minX;
      let start = candleX - span / 2;
      if (start < minX) start = minX;
      if (start + span > maxX) start = maxX - span;
      return start;
    };
    return markers
      .map((marker) => {
        const candle = candleByDate.get(marker.date);
        if (!candle) return null;
        const ids = groups.get(`${marker.date}|${marker.side}`) ?? [marker.id];
        const order = Math.max(0, ids.indexOf(marker.id));
        const labelX =
          groupStart(candle.x, ids.length) + order * metrics.markerStep;
        const anchorY = marker.side === "BUY" ? candle.yLow : candle.yHigh;
        const labelY = clamp(
          marker.side === "BUY" ? anchorY + 13 : anchorY - 13,
          geom.price.top + 9,
          geom.price.bottom - 9
        );
        return {
          marker,
          candle,
          labelX,
          labelY,
          anchorY,
          side: marker.side,
        };
      })
      .filter((item): item is NonNullable<typeof item> => item !== null);
  }, [bars, geom.price, markers, metrics.markerStep, scale, xPad]);

  const selectedIndex = Math.max(
    0,
    bars.findIndex((bar) => bar.date === daily.selected_date)
  );
  const selectedBar =
    bars.find((bar) => bar.date === daily.selected_date) ?? null;
  const hoveredBar =
    hoverIndex != null && bars[hoverIndex] ? bars[hoverIndex] : null;
  const infoBar = hoveredBar ?? selectedBar;
  const selectedX =
    bars.length > 0 && selectedBar
      ? indexToX(selectedIndex, bars.length, geom.price, xPad)
      : null;
  const lifecycleIndices = bars
    .map((bar, index) => ({ bar, index }))
    .filter(
      ({ bar }) =>
        bar.date >= position.entry_date && bar.date <= position.exit_date
    );
  const lifecycleStart =
    lifecycleIndices.length > 0
      ? indexToX(lifecycleIndices[0].index, bars.length, geom.price, xPad)
      : null;
  const lifecycleEnd =
    lifecycleIndices.length > 0
      ? indexToX(
          lifecycleIndices[lifecycleIndices.length - 1].index,
          bars.length,
          geom.price,
          xPad
        )
      : null;
  const candleWidth = Math.max(
    3,
    Math.min(
      compact ? 9 : 12,
      bars.length > 1
        ? ((geom.price.right - geom.price.left - xPad * 2) /
            (bars.length - 1)) *
            0.58
        : 8
    )
  );
  const hoverX =
    hoverIndex != null && bars[hoverIndex]
      ? indexToX(hoverIndex, bars.length, geom.price, xPad)
      : null;
  const dateTickIndices = useMemo(() => {
    if (bars.length <= (compact ? 4 : 6)) return bars.map((_, index) => index);
    const indices = new Set<number>();
    const steps = compact ? 3 : 5;
    for (let step = 0; step <= steps; step += 1) {
      indices.add(Math.round((step * (bars.length - 1)) / steps));
    }
    return [...indices].sort((a, b) => a - b);
  }, [bars, compact]);

  const activeMarker =
    markers.find(
      (marker) =>
        marker.id === activeMarkerId && marker.date === daily.selected_date
    ) ?? null;
  const hoverMarker =
    markers.find((marker) => marker.id === hoverMarkerId) ?? null;
  const detailMarker = hoverMarker ?? activeMarker;
  const activeMarkerDate =
    markers.find((marker) => marker.id === activeMarkerId)?.date ?? null;

  useEffect(() => {
    if (
      activeMarkerId &&
      activeMarkerDate &&
      daily.selected_date !== activeMarkerDate
    ) {
      setActiveMarkerId(null);
    }
  }, [activeMarkerId, activeMarkerDate, daily.selected_date]);

  const maPaths = useMemo(() => {
    const paths: Record<MaKey, string> = { ma5: "", ma10: "", ma60: "" };
    (Object.keys(MA_COLORS) as MaKey[]).forEach((key) => {
      let open = false;
      const parts: string[] = [];
      bars.forEach((bar, index) => {
        const value = bar[key];
        if (value == null || !Number.isFinite(value)) {
          open = false;
          return;
        }
        const x = indexToX(index, bars.length, geom.price, xPad);
        const y = priceToY(value, scale, geom.price);
        parts.push(`${open ? "L" : "M"} ${x.toFixed(2)} ${y.toFixed(2)}`);
        open = true;
      });
      paths[key] = parts.join(" ");
    });
    return paths;
  }, [bars, geom.price, scale, xPad]);

  const pointerIndex = (event: {
    clientX: number;
    currentTarget: SVGSVGElement;
  }): number | null => {
    if (bars.length === 0) return null;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return null;
    const x = ((event.clientX - rect.left) / rect.width) * geom.width;
    if (x < geom.price.left - 16 || x > geom.price.right + 16) return null;
    return nearestIndexForX(x, bars.length, geom.price, xPad);
  };

  const selectIndex = (index: number | null) => {
    if (index == null || !bars[index]) return;
    onSelectDate(bars[index].date);
  };

  const activateMarker = (marker: (typeof markers)[number]) => {
    onSelectDate(marker.date);
    setActiveMarkerId(marker.id);
  };

  const onKeyDown = (event: ReactKeyboardEvent<SVGSVGElement>) => {
    if (bars.length === 0) return;
    const current = selectedBar ? selectedIndex : 0;
    let next = current;
    if (event.key === "ArrowLeft") next = Math.max(0, current - 1);
    else if (event.key === "ArrowRight")
      next = Math.min(bars.length - 1, current + 1);
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = bars.length - 1;
    else return;
    event.preventDefault();
    selectIndex(next);
  };

  const maLegendItems: Array<{ key: MaKey; label: string }> = [
    { key: "ma5", label: "MA5" },
    { key: "ma10", label: "MA10" },
    { key: "ma60", label: "MA60" },
  ];

  return (
    <div
      className="space-y-1.5"
      data-testid="position-daily-panel"
      data-bar-count={bars.length}
      data-marker-count={markers.length}
      data-selected-date={daily.selected_date ?? ""}
      data-price-basis="qfq"
    >
      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          <h3 className="text-body font-semibold text-ink">日K（前复权）</h3>
          <div
            className="flex flex-wrap items-center gap-1.5 text-caption text-ink-2"
            data-testid="daily-provenance"
            data-source={qfq.source}
            data-adjust={qfq.adjust}
          >
            <Badge tone="brand">
              QFQ · {qfq.provider}
            </Badge>
            <span className="text-[11px] text-ink-3">前复权（TDX before）</span>
          </div>
          {daily.coverage.status !== "ok" ? (
            <Badge tone="warning">
              {daily.coverage.status === "missing_entry_bar"
                ? "买入日缺日K"
                : "覆盖不完整"}
            </Badge>
          ) : null}
          {daily.pre_truncated || daily.post_truncated ? (
            <Badge tone="warning">
              {daily.pre_truncated
                ? `前段不足${daily.window.pre_requested}根`
                : ""}
              {daily.pre_truncated && daily.post_truncated ? " / " : ""}
              {daily.post_truncated
                ? `后段不足${daily.window.post_requested}根`
                : ""}
            </Badge>
          ) : null}
        </div>
        <div className="hidden items-center gap-2 text-[11px] text-ink-3 md:flex">
          <span>B/S 按日期标注于蜡烛</span>
        </div>
      </div>

      <div
        className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-caption"
        data-testid="daily-ma-legend"
      >
        {maLegendItems.map(({ key, label }) => (
          <span key={key} className="inline-flex items-center gap-1">
            <span
              className="inline-block h-0.5 w-3 rounded-full"
              style={{ background: MA_COLORS[key] }}
            />
            <span style={{ color: MA_COLORS[key] }}>{label}</span>
            <span className="num text-ink-2" data-testid={`daily-ma-value-${key}`}>
              {selectedBar && selectedBar[key] != null
                ? fmtNum(selectedBar[key] as number)
                : "--"}
            </span>
          </span>
        ))}
        <span className="hidden text-[11px] text-ink-3 lg:inline">
          尾随 N 日收盘均值（前复权，含选中日）
        </span>
      </div>

      {daily.coverage.notes.length > 0 ? (
        <ul
          className="space-y-0.5 rounded-md border border-warning-line bg-warning-soft px-2.5 py-1.5 text-caption text-warning-text"
          data-testid="daily-coverage-notes"
        >
          {daily.coverage.notes.map((note, index) => (
            <li key={index}>{note}</li>
          ))}
        </ul>
      ) : null}

      <div
        className="rounded-md border border-hairline bg-panel-2 px-2.5 py-1 text-caption"
        data-testid="daily-selected-info"
      >
        {compact ? (
          <div className="grid h-[38px] grid-rows-2 items-center gap-0 overflow-hidden text-[12px] leading-[18px]">
            <div className="flex min-w-0 items-center justify-between gap-2 overflow-hidden whitespace-nowrap">
              <span className="min-w-0 truncate text-ink-2">
                {hoveredBar ? "悬停" : "选中"}：
                <span className="num text-ink">
                  {infoBar ? infoBar.date : "—"}
                </span>
              </span>
              {infoBar ? (
                <span
                  className={`num shrink-0 ${
                    infoBar.close >= infoBar.open
                      ? "text-up"
                      : "text-down"
                  }`}
                >
                  {infoBar.close >= infoBar.open ? "涨" : "跌"}{" "}
                  {fmtNum(infoBar.pct)}%
                </span>
              ) : null}
            </div>
            <div className="num min-w-0 truncate whitespace-nowrap text-ink-2">
              {infoBar ? (
                <>
                  开 {fmtNum(infoBar.open)} · 高 {fmtNum(infoBar.high)} · 低{" "}
                  {fmtNum(infoBar.low)} · 收 {fmtNum(infoBar.close)}
                </>
              ) : (
                "暂无可用交易日"
              )}
            </div>
          </div>
        ) : (
          <div className="flex h-[20px] min-w-0 items-center gap-x-3 overflow-hidden whitespace-nowrap text-[13px] leading-5">
            <span className="shrink-0 text-ink-2">
              {hoveredBar ? "悬停" : "选中"}：
              <span className="num text-ink">
                {infoBar ? infoBar.date : "—"}
              </span>
            </span>
            {infoBar ? (
              <>
                <span className="num shrink-0 text-ink-2">
                  开 {fmtNum(infoBar.open)} · 高 {fmtNum(infoBar.high)} · 低{" "}
                  {fmtNum(infoBar.low)} · 收 {fmtNum(infoBar.close)}
                </span>
                <span
                  className={`num shrink-0 ${
                    infoBar.close >= infoBar.open
                      ? "text-up"
                      : "text-down"
                  }`}
                >
                  {infoBar.close >= infoBar.open ? "涨" : "跌"}{" "}
                  {fmtNum(infoBar.pct)}%
                </span>
              </>
            ) : (
              <span className="shrink-0 text-ink-3">暂无可用交易日</span>
            )}
            <span className="ml-auto min-w-0 truncate text-[11px] text-ink-3">
              点击蜡烛选日 · 左右方向键切换
            </span>
          </div>
        )}
        <div
          className={`mt-0.5 flex min-w-0 items-center overflow-hidden ${
            compact ? "h-[38px]" : "h-[24px]"
          }`}
          data-testid="daily-marker-detail"
        >
          {detailMarker ? (
            <MarkerCompactDetail
              marker={detailMarker}
              compact={compact}
              annotationNote={
                compact ? "日期标注·未复权" : "按日期标注 · 实际未复权成交"
              }
            />
          ) : (
            <span className="w-full truncate whitespace-nowrap text-[11px] text-ink-3">
              {compact
                ? "点击/悬停 B/S 看实际成交明细（按日期标注）"
                : "B/S 仅按日期标注，点击/悬停查看实际未复权成交明细"}
            </span>
          )}
        </div>
      </div>

      {bars.length === 0 ? (
        <div className="rounded-lg border border-danger-line bg-danger-soft px-3 py-6 text-center text-body text-danger-text">
          当前图表窗口没有可用日K数据。
        </div>
      ) : (
        <svg
          viewBox={`0 0 ${geom.width} ${geom.height}`}
          width="100%"
          role="group"
          tabIndex={0}
          aria-label={`日K前复权蜡烛图与买卖点日期标注，当前选中 ${daily.selected_date ?? "无"}，使用左右方向键切换交易日`}
          data-testid="position-daily-chart"
          data-bar-count={bars.length}
          data-marker-count={markers.length}
          data-chart-width={geom.width}
          data-chart-height={geom.height}
          data-plot-left={geom.price.left}
          data-plot-right={geom.price.right}
          data-plot-top={geom.price.top}
          data-plot-bottom={geom.price.bottom}
          data-plot-padding={xPad}
          onPointerMove={(event) => {
            const index = pointerIndex(event);
            setHoverIndex(index);
          }}
          onPointerDown={(event) => {
            const index = pointerIndex(event);
            selectIndex(index);
            setHoverIndex(index);
          }}
          onClick={(event) => {
            const index = pointerIndex(event);
            selectIndex(index);
          }}
          onPointerLeave={() => setHoverIndex(null)}
          onKeyDown={onKeyDown}
          style={{
            display: "block",
            cursor: "crosshair",
            touchAction: "pan-y",
            outlineOffset: "2px",
          }}
        >
          <rect
            x="0"
            y="0"
            width={geom.width}
            height={geom.height}
            fill="transparent"
          />

          {/* 生命周期区间高亮 */}
          {lifecycleStart != null && lifecycleEnd != null ? (
            <rect
              data-testid="lifecycle-shade"
              x={lifecycleStart - candleWidth}
              y={geom.price.top}
              width={Math.max(1, lifecycleEnd - lifecycleStart) + candleWidth * 2}
              height={geom.price.bottom - geom.price.top}
              fill="var(--color-brand-soft)"
              stroke="var(--color-brand)"
              strokeOpacity="0.35"
              strokeDasharray="4 4"
            />
          ) : null}

          {/* 价格网格与刻度（无成交量副图） */}
          {nicePriceTicks(scale, compact ? 3 : 4).map((tick) => {
            const y = priceToY(tick, scale, geom.price);
            return (
              <g key={`p-${tick}`}>
                <line
                  x1={geom.price.left}
                  x2={geom.price.right}
                  y1={y}
                  y2={y}
                  stroke="var(--color-hairline)"
                  strokeWidth="1"
                />
                <text
                  x={geom.price.right + 6}
                  y={y + metrics.tickFont * 0.35}
                  fontSize={metrics.tickFont}
                  style={{ fill: "var(--color-ink-3)" }}
                >
                  {fmtNum(tick)}
                </text>
              </g>
            );
          })}

          {/* 选中/悬停竖线 */}
          {selectedX != null ? (
            <line
              data-testid="selected-candle-guide"
              x1={selectedX}
              x2={selectedX}
              y1={geom.price.top}
              y2={geom.price.bottom}
              stroke="var(--color-brand)"
              strokeWidth="1"
              strokeDasharray="3 3"
            />
          ) : null}
          {hoverX != null ? (
            <line
              data-testid="daily-hover-crosshair"
              x1={hoverX}
              x2={hoverX}
              y1={geom.price.top}
              y2={geom.price.bottom}
              stroke="var(--color-hairline-2)"
              strokeWidth="1"
            />
          ) : null}

          {/* 标准蜡烛：涨(close>open)红空心，跌(close<open)绿实心，十字星横线 + 影线 */}
          {bars.map((bar, index) => {
            const x = indexToX(index, bars.length, geom.price, xPad);
            const up = bar.close > bar.open;
            const down = bar.close < bar.open;
            const doji = bar.close === bar.open;
            const kind = up ? "up-hollow" : down ? "down-filled" : "doji";
            const color = doji
              ? "var(--color-ink-2)"
              : up
                ? "var(--color-up)"
                : "var(--color-down)";
            const yHigh = priceToY(bar.high, scale, geom.price);
            const yLow = priceToY(bar.low, scale, geom.price);
            const yOpen = priceToY(bar.open, scale, geom.price);
            const yClose = priceToY(bar.close, scale, geom.price);
            const bodyTop = Math.min(yOpen, yClose);
            const bodyHeight = Math.max(1.2, Math.abs(yOpen - yClose));
            const isSelected = bar.date === daily.selected_date;
            return (
              <g
                key={`bar-${bar.date}`}
                data-testid={`daily-candle-${bar.date}`}
                data-candle-date={bar.date}
                data-candle-kind={kind}
                data-candle-x={x.toFixed(2)}
                data-candle-high-y={yHigh.toFixed(2)}
                data-candle-low-y={yLow.toFixed(2)}
              >
                {isSelected ? (
                  <rect
                    data-testid="selected-candle"
                    x={x - candleWidth}
                    y={geom.price.top}
                    width={candleWidth * 2}
                    height={geom.price.bottom - geom.price.top}
                    fill="var(--color-brand-soft)"
                    opacity="0.75"
                  />
                ) : null}
                <line
                  data-testid="daily-candle-wick"
                  x1={x}
                  x2={x}
                  y1={yHigh}
                  y2={yLow}
                  stroke={color}
                  strokeWidth="1.3"
                />
                {doji ? (
                  <line
                    data-testid="daily-candle-body"
                    x1={x - candleWidth / 2}
                    x2={x + candleWidth / 2}
                    y1={yOpen}
                    y2={yOpen}
                    stroke={color}
                    strokeWidth="1.7"
                  />
                ) : (
                  <rect
                    data-testid="daily-candle-body"
                    x={x - candleWidth / 2}
                    y={bodyTop}
                    width={candleWidth}
                    height={bodyHeight}
                    fill={up ? "var(--color-panel)" : color}
                    stroke={color}
                    strokeWidth="1.3"
                  />
                )}
              </g>
            );
          })}

          {/* MA5 / MA10 / MA60：尾随 N 日收盘均值；缺口留空不连线 */}
          {(Object.keys(MA_COLORS) as MaKey[]).map((key) => {
            if (!maPaths[key]) return null;
            return (
              <path
                key={`ma-${key}`}
                data-testid={`daily-ma-line-${key}`}
                d={maPaths[key]}
                fill="none"
                stroke={MA_COLORS[key]}
                strokeWidth="1.6"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            );
          })}

          {/* 买卖点：小实心字母标签 + 指向对应日蜡烛的引线（不使用实际成交价做 QFQ 定位） */}
          {markerPositions.map(
            ({ marker, candle, labelX, labelY, anchorY, side }) => {
              const color =
                side === "BUY" ? "var(--color-up)" : "var(--color-down)";
              const label = side === "BUY" ? "B" : "S";
              const isActive = activeMarkerId === marker.id;
              const isHover = hoverMarkerId === marker.id;
              const stemY = side === "BUY" ? labelY - 7 : labelY + 7;
              return (
                <g
                  key={`marker-${marker.id}`}
                  data-testid={`daily-marker-${side}`}
                  data-marker-id={marker.id}
                  data-marker-date={marker.date}
                  data-marker-price={marker.price ?? ""}
                  data-anchor-kind="date-candle"
                  data-marker-anchor-x={candle.x.toFixed(2)}
                  data-marker-anchor-y={anchorY.toFixed(2)}
                  data-marker-label-x={labelX.toFixed(2)}
                  data-marker-label-y={labelY.toFixed(2)}
                  tabIndex={0}
                  role="button"
                  aria-label={`${label} ${marker.date} 按日期标注，明细为实际未复权成交`}
                  onPointerDown={(event) => event.stopPropagation()}
                  onClick={(event) => {
                    event.stopPropagation();
                    activateMarker(marker);
                  }}
                  onPointerEnter={() => setHoverMarkerId(marker.id)}
                  onPointerLeave={() =>
                    setHoverMarkerId((current) =>
                      current === marker.id ? null : current
                    )
                  }
                  onFocus={() => setHoverMarkerId(marker.id)}
                  onBlur={() =>
                    setHoverMarkerId((current) =>
                      current === marker.id ? null : current
                    )
                  }
                  onKeyDown={(event) => {
                    if (event.key === "Enter" || event.key === " ") {
                      event.preventDefault();
                      event.stopPropagation();
                      activateMarker(marker);
                    }
                  }}
                  style={{ cursor: "pointer", outline: "none" }}
                >
                  <rect
                    x={labelX - 10}
                    y={labelY - 9}
                    width="20"
                    height="18"
                    fill="transparent"
                    pointerEvents="all"
                  />
                  {(isActive || isHover) && (
                    <rect
                      x={labelX - 9.5}
                      y={labelY - 8.5}
                      width="19"
                      height="17"
                      rx="4"
                      fill="none"
                      stroke="var(--color-brand)"
                      strokeWidth="1.4"
                      pointerEvents="none"
                    />
                  )}
                  <line
                    data-testid="daily-marker-stem"
                    x1={labelX}
                    y1={stemY}
                    x2={candle.x}
                    y2={anchorY}
                    stroke={color}
                    strokeWidth="1.4"
                  />
                  <rect
                    data-testid="daily-marker-label"
                    x={labelX - 7}
                    y={labelY - 7}
                    width="14"
                    height="14"
                    rx="3"
                    fill={color}
                    stroke={color}
                  />
                  <text
                    x={labelX}
                    y={labelY + metrics.markerFont * 0.36}
                    textAnchor="middle"
                    fontSize={metrics.markerFont}
                    fontWeight="700"
                    style={{ fill: "var(--color-panel)", pointerEvents: "none" }}
                  >
                    {label}
                  </text>
                </g>
              );
            }
          )}

          {/* 日期刻度 */}
          {dateTickIndices.map((index) => {
            const bar = bars[index];
            if (!bar) return null;
            const x = indexToX(index, bars.length, geom.price, xPad);
            const anchor =
              index === 0
                ? "start"
                : index === bars.length - 1
                  ? "end"
                  : "middle";
            return (
              <text
                key={`d-${bar.date}`}
                x={x}
                y={geom.dateAxisY}
                textAnchor={anchor}
                fontSize={metrics.tickFont}
                style={{ fill: "var(--color-ink-3)" }}
              >
                {bar.date.slice(5)}
              </text>
            );
          })}

          {/* 悬停提示框（OHLC） */}
          {hoveredBar ? (
            <DailyTooltip
              bar={hoveredBar}
              x={
                hoverX ??
                selectedX ??
                indexToX(selectedIndex, bars.length, geom.price, xPad)
              }
              width={geom.width}
              top={geom.price.top}
              compact={compact}
              tickFont={metrics.tickFont}
            />
          ) : null}
        </svg>
      )}
    </div>
  );
}

function DailyTooltip({
  bar,
  x,
  width,
  top,
  compact,
  tickFont,
}: {
  bar: PositionChartDailyBar;
  x: number;
  width: number;
  top: number;
  compact: boolean;
  tickFont: number;
}) {
  const tooltipWidth = compact ? 164 : 188;
  const lineHeight = compact ? 15 : 17;
  const tooltipHeight = lineHeight * 4 + 14;
  const left = clamp(x + 12, 8, Math.max(8, width - tooltipWidth - 8));
  const rows = [
    `${bar.date} · 前复权`,
    `开 ${fmtNum(bar.open)} · 收 ${fmtNum(bar.close)}`,
    `高 ${fmtNum(bar.high)} · 低 ${fmtNum(bar.low)}`,
    `涨跌 ${fmtNum(bar.pct)}%`,
  ];
  return (
    <g pointerEvents="none" data-testid="daily-tooltip">
      <rect
        x={left}
        y={top}
        width={tooltipWidth}
        height={tooltipHeight}
        rx="8"
        fill="var(--color-panel-2)"
        stroke="var(--color-hairline-2)"
      />
      {rows.map((row, index) => (
        <text
          key={index}
          x={left + 10}
          y={top + 15 + index * lineHeight}
          fontSize={index === 0 ? tickFont + 0.5 : tickFont}
          fontWeight={index === 0 ? 600 : 400}
          style={{
            fill:
              index === 0
                ? "var(--color-ink)"
                : index === 3
                  ? bar.close >= bar.open
                    ? "var(--color-up)"
                    : "var(--color-down)"
                  : "var(--color-ink-2)",
          }}
        >
          {row}
        </text>
      ))}
    </g>
  );
}
