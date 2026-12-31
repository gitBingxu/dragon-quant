import { useEffect, useMemo, useRef, useState } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";
import type {
  PositionChartIntradayBar,
  PositionChartIntradayResponse,
  PositionChartMarker,
  PositionChartQuery,
} from "../../api/account";
import { fetchAccountPositionChartIntraday } from "../../api/account";
import { Badge } from "../../components/Badge";
import { Skeleton } from "../../components/Skeleton";
import { fmtNum } from "../../lib/format";
import {
  INTRADAY_TIME_TICKS,
  buildIntradayScale,
  clamp,
  formatShanghaiHm,
  formatSignedPct,
  intradayAxisTicks,
  intradayChartGeometry,
  intradayPctForPrice,
  intradayTimestampToX,
  interpolateLinePrice,
  priceToY,
  sessionMinuteToX,
  volumeBarColor,
} from "./positionChart";
import {
  MarkerCompactDetail,
  PositionMarkerList,
  markerPrecisionShort,
} from "./PositionMarkerList";

type IntradayMode = "line" | "candle";
type IntradayCacheEntry =
  | { status: "success"; data: PositionChartIntradayResponse }
  | { status: "error"; date: string; error: string };
type IntradayViewState =
  | { status: "idle" }
  | { status: "loading" }
  | IntradayCacheEntry;

const SKELETON_VOLUME_HEIGHTS = [36, 58, 46, 72, 54, 80, 60, 68, 44, 64, 50, 76];

/** 内部 KBar volume 保持股；界面按 A 股手（100 股/手）显示，保留小数手。 */
function fmtVolumeLotsFromShares(shares: number): string {
  if (!Number.isFinite(shares)) return "—";
  const lots = shares / 100;
  const abs = Math.abs(lots);
  if (abs >= 1e8) return `${(lots / 1e8).toFixed(2)}亿手`;
  if (abs >= 1e4) return `${(lots / 1e4).toFixed(2)}万手`;
  if (Math.abs(lots - Math.round(lots)) < 1e-9) {
    return `${Math.round(lots)}手`;
  }
  return `${lots.toFixed(2)}手`;
}

function provenanceText(
  market: PositionChartIntradayResponse["provenance"]["market"]
): string {
  const parts = [market.label];
  if (market.fallback_reason) parts.push(`回退原因：${market.fallback_reason}`);
  if (market.post_hoc) parts.push("事后补取来源");
  if (market.named_cache.detail) parts.push(market.named_cache.detail);
  return parts.join(" · ");
}

function sourceBadgeText(
  market: PositionChartIntradayResponse["provenance"]["market"],
  resolution: string,
  resolutionFallbackUsed: boolean
): string {
  if (resolution === "1min") {
    return market.source === "tdx_1min" || market.cache_hit
      ? "1分 · 未复权 · TDX 1分钟历史"
      : "1分 · 未复权 · 1分钟历史";
  }
  const tail =
    market.source === "named_cache"
      ? "命名缓存"
      : market.source === "ordinary_market_post_hoc"
        ? "普通行情（事后补取）"
        : "普通行情";
  if (resolutionFallbackUsed) {
    return `5分 · 未复权 · 分钟数据不可用 · ${tail}`;
  }
  return `5分 · 未复权 · ${tail}`;
}

export function PositionIntradayChart({
  width,
  query,
  date,
  fallbackMarkers,
  dates,
  onSelectDate,
}: {
  width: number;
  query: PositionChartQuery;
  date: string | null;
  fallbackMarkers: PositionChartMarker[];
  dates: string[];
  onSelectDate: (date: string) => void;
}) {
  const [mode, setMode] = useState<IntradayMode>("line");
  const [retryNonce, setRetryNonce] = useState(0);
  const [state, setState] = useState<IntradayViewState>({ status: "idle" });
  const [hoverIndex, setHoverIndex] = useState<number | null>(null);
  const [activeMarkerId, setActiveMarkerId] = useState<string | null>(null);
  const [hoverMarkerId, setHoverMarkerId] = useState<string | null>(null);
  const [hoverAuction, setHoverAuction] = useState(false);
  const cacheRef = useRef<Map<string, IntradayCacheEntry>>(new Map());

  useEffect(() => {
    if (!date) {
      setState({ status: "idle" });
      return;
    }
    const cached = cacheRef.current.get(date);
    if (cached) {
      setState(cached);
      return;
    }
    let cancelled = false;
    const controller = new AbortController();
    setState({ status: "loading" });
    fetchAccountPositionChartIntraday({ ...query, date }, controller.signal)
      .then((data) => {
        if (cancelled) return;
        const entry: IntradayCacheEntry = { status: "success", data };
        cacheRef.current.set(date, entry);
        setState(entry);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        const name =
          typeof error === "object" && error !== null && "name" in error
            ? String((error as { name?: unknown }).name)
            : "";
        if (name === "AbortError") return;
        const message = error instanceof Error ? error.message : String(error);
        setState({ status: "error", date, error: message });
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [
    query.run_id,
    query.code,
    query.entry_date,
    query.exit_date,
    date,
    retryNonce,
  ]);

  useEffect(() => {
    setHoverIndex(null);
    setActiveMarkerId(null);
    setHoverMarkerId(null);
    setHoverAuction(false);
  }, [date]);

  const retry = () => {
    if (!date) return;
    cacheRef.current.delete(date);
    setState({ status: "loading" });
    setRetryNonce((value) => value + 1);
  };

  const cachedEntry = date ? cacheRef.current.get(date) : undefined;
  const cachedData =
    cachedEntry?.status === "success" && cachedEntry.data.date === date
      ? cachedEntry.data
      : null;
  const stateData =
    state.status === "success" && state.data.date === date ? state.data : null;
  const data = cachedData ?? stateData;
  const currentError =
    state.status === "error" && state.date === date ? state.error : null;
  const isLoading = Boolean(date) && !data && !currentError;
  const markers = data ? data.markers : fallbackMarkers;
  const bars = data && data.status === "ok" ? data.bars : [];
  const hasPlotData =
    !isLoading &&
    !currentError &&
    Boolean(data) &&
    data?.status === "ok" &&
    bars.length > 0;
  const resolution =
    data?.resolution ?? (data && data.bars.length === 240 ? "1min" : "5min");
  const isOneMin = resolution === "1min";
  const resShort = isOneMin ? "1分" : "5分";
  const resLabel = isOneMin ? "1分钟" : "5分钟";
  const resLabelText = isOneMin ? "1 分钟" : "5 分钟";
  const uiResShort = data ? resShort : "1分";
  const uiResLabel = data ? resLabel : "1分钟";
  const uiResLabelText = data ? resLabelText : "1 分钟";
  const uiResShortNum = uiResShort.replace("分", "");
  const uiResNum = uiResLabel.replace("分钟", "");
  const intervalMinutes = isOneMin ? 1 : 5;
  const expectedBarCount =
    data?.coverage?.expected_bar_count ?? (isOneMin ? 240 : 48);
  const resolutionFallbackUsed = Boolean(data?.resolution_fallback?.used);
  const compact = width < 520;
  const geom = useMemo(
    () => intradayChartGeometry(width, compact ? 158 : 184),
    [width, compact]
  );
  const metrics = geom.metrics;
  const xPad = compact ? 8 : 14;
  const averagePoints = data?.average.points ?? [];
  const auctionDisplay = data?.opening_auction?.display ?? null;
  const auctionPoint = data?.average.auction_point ?? null;
  const firstBarDisplay = data?.display_first_bar ?? null;
  const auctionPrice = auctionDisplay?.price ?? auctionPoint?.value ?? null;
  const scaleAveragePoints = useMemo(() => {
    if (auctionPoint) {
      return [
        ...averagePoints,
        { timestamp: auctionPoint.timestamp, value: auctionPoint.value },
      ];
    }
    return averagePoints;
  }, [auctionPoint, averagePoints]);
  const scale = useMemo(
    () =>
      buildIntradayScale(
        bars,
        scaleAveragePoints,
        data?.previous_close,
        auctionPrice != null ? [auctionPrice] : []
      ),
    [bars, scaleAveragePoints, data?.previous_close, auctionPrice]
  );
  const displayedVolumeFor = (index: number, rawVolume: number): number => {
    if (
      index === 0 &&
      firstBarDisplay?.adjusted_for_auction &&
      Number.isFinite(firstBarDisplay.display_volume)
    ) {
      return Math.max(0, firstBarDisplay.display_volume);
    }
    return rawVolume;
  };
  const maxVolume = useMemo(() => {
    const volumes = bars.map((bar, index) =>
      displayedVolumeFor(index, bar.volume)
    );
    if (auctionDisplay && auctionDisplay.shares > 0) {
      volumes.push(auctionDisplay.shares);
    }
    return Math.max(1, ...volumes);
  }, [auctionDisplay, bars, firstBarDisplay]);
  const intradayMarkers = markers.filter(
    (marker) =>
      marker.time_precision === "intraday" &&
      marker.execution_timestamp_ms != null
  );
  const dayOnlyMarkers = markers.filter(
    (marker) => marker.time_precision !== "intraday"
  );

  const linePoints = useMemo(() => {
    if (bars.length === 0) return [] as Array<{ x: number; price: number }>;
    const points: Array<{ x: number; price: number }> = [
      {
        x: sessionMinuteToX(0, geom.price, xPad),
        price: auctionPrice ?? bars[0].open,
      },
    ];
    for (const bar of bars) {
      points.push({
        x: intradayTimestampToX(bar.timestamp, geom.price, xPad),
        price: bar.close,
      });
    }
    return points;
  }, [auctionPrice, bars, geom.price, xPad]);

  const priceLinePath = useMemo(() => {
    if (linePoints.length === 0) return "";
    return linePoints
      .map((point, index) => {
        const y = priceToY(point.price, scale, geom.price);
        return `${index === 0 ? "M" : "L"} ${point.x.toFixed(2)} ${y.toFixed(2)}`;
      })
      .join(" ");
  }, [linePoints, geom.price, scale]);

  const averagePath = useMemo(() => {
    if (!data || data.average.status !== "ok") return "";
    const points: Array<{ timestamp: number; value: number }> = [];
    if (data.average.connected_from_auction && auctionPoint) {
      points.push({
        timestamp: auctionPoint.timestamp,
        value: auctionPoint.value,
      });
    }
    points.push(...averagePoints);
    if (points.length === 0) return "";
    return points
      .map((point, index) => {
        const x = intradayTimestampToX(point.timestamp, geom.price, xPad);
        const y = priceToY(point.value, scale, geom.price);
        return `${index === 0 ? "M" : "L"} ${x.toFixed(2)} ${y.toFixed(2)}`;
      })
      .join(" ");
  }, [auctionPoint, averagePoints, data, geom.price, scale, xPad]);

  const markerPositions = useMemo(() => {
    if (bars.length === 0) return [];
    const base = intradayMarkers
      .map((marker) => {
        const execMs = marker.execution_timestamp_ms;
        if (execMs == null) return null;
        let anchorX: number;
        let anchorPrice: number | null = null;
        let anchorBarTime: string | null = null;
        let anchorBarTimestamp: number | null = null;
        if (mode === "line") {
          anchorX = intradayTimestampToX(execMs, geom.price, xPad);
          anchorPrice = interpolateLinePrice(linePoints, anchorX);
        } else {
          let idx = bars.findIndex((bar) => bar.timestamp >= execMs);
          if (idx < 0) idx = bars.length - 1;
          const bar = bars[idx];
          if (!bar) return null;
          anchorX = intradayTimestampToX(bar.timestamp, geom.price, xPad);
          anchorPrice = bar.close;
          anchorBarTime = bar.time;
          anchorBarTimestamp = bar.timestamp;
        }
        if (anchorPrice == null || !Number.isFinite(anchorPrice)) return null;
        const anchorY = priceToY(anchorPrice, scale, geom.price);
        return {
          marker,
          anchorX,
          anchorY,
          anchorPrice,
          anchorBarTime,
          anchorBarTimestamp,
          side: marker.side,
          date: marker.date,
          labelX: anchorX,
          labelY: anchorY,
        };
      })
      .filter((item): item is NonNullable<typeof item> => item !== null);
    type Item = (typeof base)[number];
    const grouped = new Map<string, Item[]>();
    for (const item of base) {
      const key = `${item.date}|${item.side}`;
      const list = grouped.get(key) ?? [];
      list.push(item);
      grouped.set(key, list);
    }
    const threshold = metrics.markerStep * 1.45;
    const placed: Item[] = [];
    for (const list of grouped.values()) {
      list.sort((a, b) => a.anchorX - b.anchorX);
      let cluster: Item[] = [];
      const flush = () => {
        if (cluster.length === 0) return;
        const minX = geom.price.left + 9;
        const maxX = geom.price.right - 9;
        const rawX = cluster.map(
          (item, index) =>
            item.anchorX +
            (index - (cluster.length - 1) / 2) * metrics.markerStep
        );
        const low = Math.min(...rawX);
        const high = Math.max(...rawX);
        let shift = 0;
        if (low < minX) shift = minX - low;
        if (high + shift > maxX) shift = maxX - high;
        cluster.forEach((item, index) => {
          item.labelX = clamp(rawX[index] + shift, minX, maxX);
          const preferredY =
            item.side === "BUY" ? item.anchorY - 16 : item.anchorY + 16;
          item.labelY = clamp(
            preferredY,
            geom.price.top + 9,
            geom.price.bottom - 9
          );
          placed.push(item);
        });
        cluster = [];
      };
      for (const item of list) {
        if (
          cluster.length > 0 &&
          item.anchorX - cluster[cluster.length - 1].anchorX > threshold
        ) {
          flush();
        }
        cluster.push(item);
      }
      flush();
    }
    return placed;
  }, [
    bars,
    geom.price,
    intradayMarkers,
    linePoints,
    metrics.markerStep,
    mode,
    scale,
    xPad,
  ]);

  const hoverBar: PositionChartIntradayBar | null =
    hoverIndex != null && bars[hoverIndex] ? bars[hoverIndex] : null;
  const selectedInfoBar =
    hoverBar ?? (bars.length > 0 ? bars[bars.length - 1] : null);
  const barSpacing =
    (geom.price.right - geom.price.left - xPad * 2) / 240 * intervalMinutes;
  const candleWidth = Math.max(
    isOneMin ? (compact ? 0.75 : 1.0) : (compact ? 2.2 : 2.2),
    Math.min(
      isOneMin ? (compact ? 1.4 : 2.2) : (compact ? 5 : 8),
      bars.length > 1 ? barSpacing * 0.62 : isOneMin ? 1.2 : 4
    )
  );
  const volumeBarWidth = isOneMin
    ? Math.max(compact ? 0.7 : 0.9, candleWidth)
    : Math.max(1.5, candleWidth);
  const activeMarker =
    markers.find((marker) => marker.id === activeMarkerId) ?? null;
  const hoverMarker =
    markers.find((marker) => marker.id === hoverMarkerId) ?? null;
  const detailMarker = hoverMarker ?? activeMarker;

  const averageAtBar = (bar: PositionChartIntradayBar | null): number | null => {
    if (!data || data.average.status !== "ok") return null;
    if (!bar) {
      return averagePoints.length > 0
        ? averagePoints[averagePoints.length - 1].value
        : null;
    }
    for (let index = averagePoints.length - 1; index >= 0; index -= 1) {
      if (averagePoints[index].timestamp <= bar.timestamp) {
        return averagePoints[index].value;
      }
    }
    return null;
  };
  const selectedAverage = averageAtBar(selectedInfoBar);
  const previousCloseValue = data?.previous_close?.value ?? null;
  const selectedPct =
    selectedInfoBar && previousCloseValue != null
      ? intradayPctForPrice(selectedInfoBar.close, data?.previous_close)
      : null;
  const selectedInfoIndex =
    hoverBar && hoverIndex != null ? hoverIndex : bars.length - 1;
  const selectedRawVolume = selectedInfoBar?.volume ?? null;
  const selectedDisplayVolume = selectedInfoBar
    ? displayedVolumeFor(selectedInfoIndex, selectedInfoBar.volume)
    : null;
  const selectedVolumeAdjusted =
    selectedInfoIndex === 0 &&
    Boolean(firstBarDisplay?.adjusted_for_auction) &&
    selectedDisplayVolume !== null &&
    selectedRawVolume !== null &&
    Math.abs(selectedDisplayVolume - selectedRawVolume) > 1e-9;
  const auctionHoverActive = Boolean(hoverAuction && bars.length > 0);

  const pointerIndex = (
    event: ReactPointerEvent<SVGSVGElement>
  ): number | null => {
    if (bars.length === 0) return null;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return null;
    const x = ((event.clientX - rect.left) / rect.width) * geom.width;
    if (x < geom.price.left || x > geom.price.right) return null;
    let nearest = 0;
    let best = Infinity;
    bars.forEach((bar, index) => {
      const distance = Math.abs(
        intradayTimestampToX(bar.timestamp, geom.price, xPad) - x
      );
      if (distance < best) {
        best = distance;
        nearest = index;
      }
    });
    return nearest;
  };

  const handlePointerMove = (event: ReactPointerEvent<SVGSVGElement>) => {
    if (bars.length === 0) {
      setHoverIndex(null);
      setHoverAuction(false);
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const x = ((event.clientX - rect.left) / rect.width) * geom.width;
    if (x < geom.price.left - 16 || x > geom.price.right + 16) {
      setHoverIndex(null);
      setHoverAuction(false);
      return;
    }
    const auctionX = sessionMinuteToX(0, geom.price, xPad);
    const auctionRadius = compact
      ? Math.max(barSpacing * 0.45, 0.9)
      : Math.max(2.0, Math.min(barSpacing * 0.45, 4.0));
    if (
      x >= geom.price.left &&
      x <= geom.price.right &&
      Math.abs(x - auctionX) <= auctionRadius
    ) {
      setHoverAuction(true);
      setHoverIndex(null);
      return;
    }
    setHoverAuction(false);
    setHoverIndex(pointerIndex(event));
  };

  const hoverX = auctionHoverActive
    ? sessionMinuteToX(0, geom.price, xPad)
    : hoverIndex != null && bars[hoverIndex]
      ? intradayTimestampToX(bars[hoverIndex].timestamp, geom.price, xPad)
      : null;

  const dateIndex = date ? dates.indexOf(date) : -1;
  const prevDate = dateIndex > 0 ? dates[dateIndex - 1] : null;
  const nextDate =
    dateIndex >= 0 && dateIndex < dates.length - 1
      ? dates[dateIndex + 1]
      : null;

  return (
    <div
      className="space-y-1.5"
      data-testid="position-intraday-panel"
      data-date={date ?? ""}
      data-average-status={data?.average.status ?? ""}
      data-average-basis={data?.average.basis ?? ""}
      data-average-connected={data?.average.connected_from_auction ? "true" : "false"}
      data-resolution={data?.resolution ?? ""}
      data-requested-resolution={data?.requested_resolution ?? "1min"}
      data-resolution-fallback-used={resolutionFallbackUsed ? "true" : "false"}
      data-expected-bar-count={expectedBarCount}
      data-opening-auction-status={data?.opening_auction?.status ?? ""}
      data-overlap-status={data?.opening_auction?.overlap?.status ?? ""}
      data-first-bar-adjusted={firstBarDisplay?.adjusted_for_auction ? "true" : "false"}
      data-previous-close={previousCloseValue ?? ""}
    >
      <div
        className={
          compact
            ? "flex flex-col items-stretch gap-1"
            : "flex items-center justify-between gap-x-2"
        }
        data-testid="intraday-header"
      >
        <div className="flex min-w-0 flex-1 items-center gap-x-2 overflow-hidden whitespace-nowrap">
          <h3 className="shrink-0 text-body font-semibold text-ink">
            <span className="inline-block w-[1em] text-center">{uiResShortNum}</span>分走势 ·{" "}
            <span className="num inline-block w-[78px] text-left">
              {date ?? "—"}
            </span>
          </h3>
          <div
            className="flex min-h-[24px] min-w-0 flex-1 items-center gap-1.5 overflow-hidden text-caption text-ink-2"
            data-testid="intraday-provenance"
            data-source={data?.provenance.market.source ?? ""}
            data-loading={isLoading ? "true" : "false"}
          >
            {data ? (
              <Badge
                tone={data.provenance.market.fallback ? "outline" : "brand"}
                className="min-w-0 max-w-full overflow-hidden"
              >
                <span className="truncate">
                  {sourceBadgeText(
                    data.provenance.market,
                    data.resolution,
                    Boolean(data.resolution_fallback?.used)
                  )}
                </span>
              </Badge>
            ) : currentError ? (
              <Badge
                tone="outline"
                className="min-w-0 max-w-full overflow-hidden"
              >
                分时 · 加载失败
              </Badge>
            ) : (
              <Badge
                tone="outline"
                className="min-w-0 max-w-full overflow-hidden"
              >
                1分 · 加载中
              </Badge>
            )}
            {data && !data.coverage.complete ? (
              <span className="shrink-0 text-[11px] text-ink-3">
                本日不足 {expectedBarCount} 根
              </span>
            ) : null}
          </div>
        </div>
        <div
          className="inline-flex shrink-0 items-center gap-0.5 self-start rounded-lg border border-hairline bg-panel-2 p-0.5"
          role="group"
          aria-label={`${uiResLabel}视图模式`}
        >
          <button
            type="button"
            className={`rounded-md px-2 py-1 text-caption ${
              mode === "line"
                ? "bg-brand-soft font-semibold text-brand-bright"
                : "text-ink-2 hover:bg-hover"
            }`}
            aria-pressed={mode === "line"}
            aria-label={`${uiResLabel}价格线`}
            onClick={() => setMode("line")}
          >
            <span className="inline-block w-[0.85em] text-center">{uiResNum}</span>分钟价格线
          </button>
          <button
            type="button"
            className={`rounded-md px-2 py-1 text-caption ${
              mode === "candle"
                ? "bg-brand-soft font-semibold text-brand-bright"
                : "text-ink-2 hover:bg-hover"
            }`}
            aria-pressed={mode === "candle"}
            aria-label={`${uiResLabel}K线`}
            onClick={() => setMode("candle")}
          >
            <span className="inline-block w-[0.85em] text-center">{uiResNum}</span>分钟K线
          </button>
        </div>
      </div>

      <div
        className="rounded-md border border-hairline bg-panel-2 px-2.5 py-1 text-caption"
        data-testid="intraday-hover-info"
        data-hover-kind={auctionHoverActive ? "auction" : "bar"}
      >
        {hasPlotData ? (
          <>
            {compact ? (
              <div className="grid h-[38px] grid-rows-2 items-center gap-0 overflow-hidden text-[12px] leading-[18px]">
                {auctionHoverActive ? (
                  auctionDisplay ? (
                  <>
                    <div className="flex min-w-0 items-center gap-x-2 overflow-hidden whitespace-nowrap">
                      <span className="shrink-0 font-semibold text-warning-text">
                        集合竞价 {auctionDisplay.auction_time}→09:30
                      </span>
                      <span className="num shrink-0 text-ink">
                        价 {fmtNum(auctionDisplay.price)}
                      </span>
                      <span className="num min-w-0 truncate text-ink-2">
                        量 {fmtVolumeLotsFromShares(auctionDisplay.shares)}
                      </span>
                    </div>
                    <div className="flex min-w-0 items-center gap-x-2 overflow-hidden whitespace-nowrap">
                      <span className="num shrink-0 text-ink-2">
                        额 ¥{fmtNum(auctionDisplay.amount)}
                      </span>
                      <span className="min-w-0 truncate text-ink-3">
                        {auctionDisplay.display_note}
                      </span>
                    </div>
                  </>
                  ) : (
                    <>
                      <div className="flex min-w-0 items-center gap-x-2 overflow-hidden whitespace-nowrap">
                        <span className="shrink-0 font-semibold text-warning-text">
                          集合竞价 09:25→09:30
                        </span>
                        <span className="num shrink-0 text-ink">
                          开盘价 {fmtNum(bars[0]?.open ?? null)}
                        </span>
                        <span className="shrink-0 text-warning-text">
                          竞价量/额缺失
                        </span>
                      </div>
                      <div className="flex min-w-0 items-center gap-x-2 overflow-hidden whitespace-nowrap">
                        <span className="min-w-0 truncate text-ink-3">
                          无已验证 09:25 opening print，09:30 起点采用首根开盘价
                        </span>
                      </div>
                    </>
                  )
                ) : (
                  <>
                    <div className="flex min-w-0 items-center gap-x-2 overflow-hidden whitespace-nowrap">
                      <span className="shrink-0 text-ink-2">
                        {hoverBar ? "悬停" : "末根"}：
                        <span className="num text-ink">
                          {selectedInfoBar ? selectedInfoBar.time : "—"}
                        </span>
                      </span>
                      {selectedInfoBar ? (
                        <>
                          <span
                            className="num shrink-0 text-ink"
                            data-testid="intraday-close-value"
                          >
                            收 {fmtNum(selectedInfoBar.close)}
                          </span>
                          <span
                            className={`num shrink-0 ${
                              selectedPct == null
                                ? "text-ink-3"
                                : selectedPct >= 0
                                  ? "text-up"
                                  : "text-down"
                            }`}
                            data-testid="intraday-pct-value"
                          >
                            {selectedPct == null
                              ? "涨跌 —"
                              : formatSignedPct(selectedPct)}
                          </span>
                          <span
                            className="num min-w-0 truncate text-ink-2"
                            data-testid="intraday-avg-value"
                          >
                            均价{" "}
                            {selectedAverage != null
                              ? fmtNum(selectedAverage)
                              : data?.average.status === "ok"
                                ? "—"
                                : "不可用"}
                          </span>
                        </>
                      ) : null}
                    </div>
                    <div className="flex min-w-0 items-center gap-x-2 overflow-hidden whitespace-nowrap">
                      <span
                        className="num min-w-0 truncate text-ink-2"
                        data-testid="intraday-prior-close-value"
                      >
                        {data?.previous_close?.label ?? "前收（未复权）"}{" "}
                        {previousCloseValue != null
                          ? fmtNum(previousCloseValue)
                          : "不可用"}
                      </span>
                      {selectedInfoBar && selectedDisplayVolume != null ? (
                        <span
                          className="num shrink-0 text-ink-2"
                          data-testid="intraday-volume-value"
                          title={
                            selectedVolumeAdjusted && selectedRawVolume != null
                              ? `显示量 ${selectedDisplayVolume} 股（${fmtVolumeLotsFromShares(selectedDisplayVolume)}；拆分集合竞价后）；原始首根 ${selectedRawVolume} 股（${fmtVolumeLotsFromShares(selectedRawVolume)}）`
                              : `显示量 ${selectedDisplayVolume} 股（${fmtVolumeLotsFromShares(selectedDisplayVolume)}）；原始 ${selectedRawVolume ?? selectedDisplayVolume} 股`
                          }
                        >
                          量 {fmtVolumeLotsFromShares(selectedDisplayVolume)}
                          {selectedVolumeAdjusted && selectedRawVolume != null
                            ? `（原 ${fmtVolumeLotsFromShares(selectedRawVolume)}）`
                            : ""}
                        </span>
                      ) : null}
                      {data?.average.status !== "ok" ? (
                        <span
                          className="shrink-0 text-warning-text"
                          data-testid="intraday-average-unavailable"
                          title={data?.average.note ?? undefined}
                        >
                          （量额不可用）
                        </span>
                      ) : null}
                    </div>
                  </>
                )}
              </div>
            ) : (
              <div className="flex h-[20px] min-w-0 items-center gap-x-2.5 overflow-hidden whitespace-nowrap text-[13px] leading-5">
                {auctionHoverActive ? (
                  auctionDisplay ? (
                  <>
                    <span className="shrink-0 font-semibold text-warning-text">
                      集合竞价 {auctionDisplay.auction_time}（绘制于 09:30）
                    </span>
                    <span className="num shrink-0 text-ink">
                      价 {fmtNum(auctionDisplay.price)}
                    </span>
                    <span className="num shrink-0 text-ink-2">
                      量 {fmtVolumeLotsFromShares(auctionDisplay.shares)}
                    </span>
                    <span className="num shrink-0 text-ink-2">
                      额 ¥{fmtNum(auctionDisplay.amount)}
                    </span>
                    <span className="min-w-0 truncate text-[11px] text-ink-3">
                      {auctionDisplay.display_note}
                    </span>
                  </>
                  ) : (
                    <>
                      <span className="shrink-0 font-semibold text-warning-text">
                        集合竞价 09:25（绘制于 09:30）
                      </span>
                      <span className="num shrink-0 text-ink">
                        开盘价 {fmtNum(bars[0]?.open ?? null)}
                      </span>
                      <span className="shrink-0 text-warning-text">
                        竞价量/额缺失
                      </span>
                      <span className="min-w-0 truncate text-[11px] text-ink-3">
                        无已验证 09:25 opening print，09:30 起点采用首根开盘价
                      </span>
                    </>
                  )
                ) : (
                  <>
                    <span className="shrink-0 text-ink-2">
                      {hoverBar ? "悬停" : "末根"}：
                      <span className="num text-ink">
                        {selectedInfoBar ? selectedInfoBar.time : "—"}
                      </span>
                    </span>
                    {selectedInfoBar ? (
                      <>
                        <span className="num hidden shrink-0 text-ink-2 sm:inline">
                          开 {fmtNum(selectedInfoBar.open)} · 高{" "}
                          {fmtNum(selectedInfoBar.high)} · 低{" "}
                          {fmtNum(selectedInfoBar.low)}
                        </span>
                        <span
                          className="num shrink-0 text-ink"
                          data-testid="intraday-close-value"
                        >
                          收 {fmtNum(selectedInfoBar.close)}
                        </span>
                        <span
                          className={`num shrink-0 ${
                            selectedPct == null
                              ? "text-ink-3"
                              : selectedPct >= 0
                                ? "text-up"
                                : "text-down"
                          }`}
                          data-testid="intraday-pct-value"
                        >
                          {selectedPct == null
                            ? "涨跌 —"
                            : formatSignedPct(selectedPct)}
                        </span>
                        <span
                          className="num shrink-0 text-ink-2"
                          data-testid="intraday-avg-value"
                        >
                          均价{" "}
                          {selectedAverage != null
                            ? fmtNum(selectedAverage)
                            : data?.average.status === "ok"
                              ? "—"
                              : "不可用"}
                        </span>
                        {data?.average.status !== "ok" ? (
                          <span
                            className="shrink-0 text-warning-text"
                            data-testid="intraday-average-unavailable"
                            title={data?.average.note ?? undefined}
                          >
                            （量额不可用）
                          </span>
                        ) : null}
                        <span
                          className="num shrink-0 text-ink-2"
                          data-testid="intraday-prior-close-value"
                        >
                          {data?.previous_close?.label ?? "前收（未复权）"}{" "}
                          {previousCloseValue != null
                            ? fmtNum(previousCloseValue)
                            : "不可用"}
                        </span>
                        {selectedDisplayVolume != null ? (
                          <span
                            className="num shrink-0 text-ink-2"
                            data-testid="intraday-volume-value"
                            title={
                              selectedVolumeAdjusted &&
                              selectedRawVolume != null
                                ? `显示量 ${selectedDisplayVolume} 股（${fmtVolumeLotsFromShares(selectedDisplayVolume)}；拆分集合竞价后）；原始首根 ${selectedRawVolume} 股（${fmtVolumeLotsFromShares(selectedRawVolume)}）`
                                : `显示量 ${selectedDisplayVolume} 股（${fmtVolumeLotsFromShares(selectedDisplayVolume)}）；原始 ${selectedRawVolume ?? selectedDisplayVolume} 股`
                            }
                          >
                            量 {fmtVolumeLotsFromShares(selectedDisplayVolume)}
                            {selectedVolumeAdjusted &&
                            selectedRawVolume != null
                              ? `（原 ${fmtVolumeLotsFromShares(selectedRawVolume)}）`
                              : ""}
                          </span>
                        ) : null}
                        {previousCloseValue != null ? (
                          <span className="min-w-0 truncate text-[11px] text-ink-3">
                            涨跌幅相对前收（未复权）
                          </span>
                        ) : null}
                      </>
                    ) : null}
                  </>
                )}
              </div>
            )}
            <div
              className={`mt-0.5 flex min-w-0 items-center overflow-hidden ${
                compact ? "h-[38px]" : "h-[24px]"
              }`}
              data-testid="intraday-marker-detail"
            >
              {detailMarker ? (
                <MarkerCompactDetail
                  marker={detailMarker}
                  compact={compact}
                  annotationNote={
                    compact
                      ? `${uiResShort}锚点·实际成交`
                      : `${uiResShort}图锚点 · 实际成交`
                  }
                />
              ) : (
                <span className="w-full truncate whitespace-nowrap text-[11px] text-ink-3">
                  {compact
                    ? `点击/悬停 B/S 看实际成交（${uiResShort}锚点）`
                    : `点击或悬停 B/S 查看实际成交（${uiResShort}图锚点，记录价可能不同于曲线显示）`}
                </span>
              )}
            </div>
          </>
        ) : (
          <>
            {compact ? (
              <div
                className="grid h-[38px] grid-rows-2 items-center gap-0 overflow-hidden"
                aria-hidden="true"
              >
                <div className="flex items-center gap-x-2 overflow-hidden whitespace-nowrap">
                  <Skeleton className="h-3.5 w-16" />
                  <Skeleton className="h-3.5 w-14" />
                  <Skeleton className="h-3.5 w-16" />
                  <Skeleton className="h-3.5 w-16" />
                </div>
                <div className="flex items-center gap-x-2 overflow-hidden whitespace-nowrap">
                  <Skeleton className="h-3.5 w-28" />
                  <Skeleton className="h-3.5 w-16" />
                </div>
              </div>
            ) : (
              <div
                className="flex h-[20px] items-center gap-x-3 overflow-hidden"
                aria-hidden="true"
              >
                <Skeleton className="h-3.5 w-20" />
                <Skeleton className="h-3.5 w-48" />
                <Skeleton className="h-3.5 w-16" />
                <Skeleton className="h-3.5 w-20" />
                <Skeleton className="h-3.5 w-32" />
              </div>
            )}
            <div
              className={`mt-0.5 flex min-w-0 items-center overflow-hidden ${
                compact ? "h-[38px]" : "h-[24px]"
              }`}
              data-testid="intraday-marker-detail"
            >
              {isLoading ? (
                compact ? (
                  <div
                    className="grid h-full w-full grid-rows-2 items-center gap-0"
                    aria-hidden="true"
                  >
                    <Skeleton className="h-3.5 w-48" />
                    <Skeleton className="h-3.5 w-56" />
                  </div>
                ) : (
                  <div
                    className="flex h-full w-full items-center gap-2"
                    aria-hidden="true"
                  >
                    <Skeleton className="h-4 w-20" />
                    <Skeleton className="h-4 w-44" />
                    <Skeleton className="h-4 flex-1" />
                  </div>
                )
              ) : (
                <span className="w-full truncate whitespace-nowrap text-[11px] text-ink-3">
                  {currentError
                    ? "分时行情加载失败，等待重试"
                    : data?.status !== "ok"
                      ? `该交易日 ${uiResLabelText}行情不可用`
                      : `暂无 ${uiResLabelText}行情数据`}
                </span>
              )}
            </div>
          </>
        )}
      </div>

      <div
        data-testid="intraday-chart-frame"
        className="relative w-full overflow-hidden"
        style={{ height: geom.height }}
      >
        {isLoading ? (
          <div
            className="relative h-full w-full overflow-hidden rounded-md border border-hairline bg-panel-2 p-2"
            role="status"
            aria-live="polite"
            aria-busy="true"
            data-testid="intraday-loading"
          >
            <div aria-hidden="true" className="flex h-full flex-col gap-1.5">
              <div className="relative min-h-0 flex-1 overflow-hidden rounded-md border border-hairline bg-panel">
                <Skeleton className="absolute left-8 right-10 top-2 h-[70%] rounded-lg opacity-45" />
                <div
                  className="absolute inset-x-8 top-2 flex flex-col justify-between"
                  style={{ height: "70%" }}
                >
                  <Skeleton className="h-1.5 w-full opacity-60" />
                  <Skeleton className="h-1.5 w-full opacity-60" />
                  <Skeleton className="h-1.5 w-full opacity-60" />
                </div>
                <div className="absolute bottom-2 left-8 right-10 flex h-[16%] items-end gap-1">
                  {SKELETON_VOLUME_HEIGHTS.map((height, index) => (
                    <Skeleton
                      key={index}
                      className="flex-1 rounded-t-sm opacity-65"
                      style={{ height: `${height}%` }}
                    />
                  ))}
                </div>
              </div>
              <div className="flex items-center justify-between px-1">
                {INTRADAY_TIME_TICKS.map((tick) => (
                  <Skeleton key={tick.minute} className="h-2 w-8" />
                ))}
              </div>
            </div>
            <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
              <span className="rounded-md border border-hairline bg-panel px-3 py-1 text-caption text-ink-2">
                正在加载 {date} 的 {uiResLabelText}行情
              </span>
            </div>
          </div>
        ) : currentError ? (
          <div
            className="flex h-full w-full flex-col items-center justify-center gap-2 rounded-md border border-danger-line bg-danger-soft px-3 text-center text-caption text-danger-text"
            role="alert"
            data-testid="intraday-error"
          >
            <div className="max-h-[44px] max-w-full overflow-hidden break-words">
              分时数据加载失败：{currentError}
            </div>
            <button
              type="button"
              className="rounded-md border border-hairline bg-panel px-2.5 py-1 text-caption text-ink hover:bg-hover"
              onClick={retry}
            >
              重试加载 {date}
            </button>
          </div>
        ) : data && data.status !== "ok" ? (
          <div
            className="flex h-full w-full flex-col items-center justify-center gap-2 rounded-md border border-warning-line bg-warning-soft px-3 text-center text-caption text-warning-text"
            role="status"
            data-testid="intraday-unavailable"
          >
            <div className="max-h-[44px] max-w-full overflow-hidden break-words font-semibold">
              {data.error?.message ?? `该交易日 ${resLabel}K不可用`}
            </div>
            <button
              type="button"
              className="rounded-md border border-hairline bg-panel px-2.5 py-1 text-caption text-ink hover:bg-hover"
              onClick={retry}
            >
              重试加载 {date}
            </button>
          </div>
        ) : data && data.status === "ok" && bars.length === 0 ? (
          <div
            className="flex h-full w-full items-center justify-center rounded-md border border-warning-line bg-warning-soft px-3 text-center text-caption text-warning-text"
            data-testid="intraday-empty"
          >
            该交易日没有可绘制的 {resLabelText}K。
          </div>
        ) : (
          <svg
            viewBox={`0 0 ${geom.width} ${geom.height}`}
            width="100%"
            role="img"
            aria-label={`${date} ${resLabel}未复权价量图，${mode === "line" ? "价格线与均价线" : "K线"}模式`}
            data-testid="position-intraday-chart"
            data-mode={mode}
            data-chart-width={geom.width}
            data-chart-height={geom.height}
            data-plot-left={geom.price.left}
            data-plot-right={geom.price.right}
            data-plot-top={geom.price.top}
            data-plot-bottom={geom.price.bottom}
            data-volume-top={geom.volume.top}
            data-volume-bottom={geom.volume.bottom}
            data-plot-padding={xPad}
            data-price-basis="raw_unadjusted"
            onPointerMove={handlePointerMove}
            onPointerLeave={() => {
              setHoverIndex(null);
              setHoverAuction(false);
            }}
            style={{ display: "block", touchAction: "pan-y" }}
          >
            <rect
              x="0"
              y="0"
              width={geom.width}
              height={geom.height}
              fill="transparent"
            />
            {/* 左价格 / 右涨跌幅刻度（围绕前收对称时有涨跌幅；否则仅价格） */}
            {intradayAxisTicks(scale).map((tick) => {
              const y = priceToY(tick, scale, geom.price);
              const pct = intradayPctForPrice(tick, data?.previous_close);
              return (
                <g key={`ip-${tick}`}>
                  <line
                    x1={geom.price.left}
                    x2={geom.price.right}
                    y1={y}
                    y2={y}
                    stroke="var(--color-hairline)"
                    strokeWidth="1"
                  />
                  <text
                    x={geom.price.left - 6}
                    y={y + metrics.tickFont * 0.35}
                    textAnchor="end"
                    fontSize={metrics.tickFont}
                    data-testid="intraday-price-tick"
                    style={{ fill: "var(--color-ink-3)" }}
                  >
                    {fmtNum(tick)}
                  </text>
                  {pct != null ? (
                    <text
                      x={geom.price.right + 6}
                      y={y + metrics.tickFont * 0.35}
                      textAnchor="start"
                      fontSize={metrics.tickFont}
                      data-testid="intraday-pct-tick"
                      style={{
                        fill:
                          Math.abs(pct) < 1e-9
                            ? "var(--color-ink-2)"
                            : pct > 0
                              ? "var(--color-up)"
                              : "var(--color-down)",
                      }}
                    >
                      {formatSignedPct(pct)}
                    </text>
                  ) : null}
                </g>
              );
            })}
            {scale.baseline != null ? (
              <line
                data-testid="intraday-prior-close-line"
                x1={geom.price.left}
                x2={geom.price.right}
                y1={priceToY(scale.baseline, scale, geom.price)}
                y2={priceToY(scale.baseline, scale, geom.price)}
                stroke="var(--color-ink-2)"
                strokeWidth="1"
                strokeDasharray="5 4"
                opacity="0.85"
              />
            ) : null}
            <line
              x1={geom.price.left}
              x2={geom.price.right}
              y1={geom.volume.bottom}
              y2={geom.volume.bottom}
              stroke="var(--color-hairline-2)"
            />
            <text
              x={geom.volume.left}
              y={geom.volume.top - 3}
              fontSize={metrics.tickFont}
              style={{ fill: "var(--color-ink-3)" }}
            >
              成交量(手)
            </text>
            {/* 午休压缩分界线（11:30 / 13:00 同一位置） */}
            <line
              x1={sessionMinuteToX(120, geom.price, xPad)}
              x2={sessionMinuteToX(120, geom.price, xPad)}
              y1={geom.price.top}
              y2={geom.volume.bottom}
              stroke="var(--color-hairline-2)"
              strokeDasharray="3 4"
            />

            {averagePath ? (
              <path
                data-testid="intraday-avg-line"
                d={averagePath}
                fill="none"
                stroke="var(--color-warning)"
                strokeWidth="1.6"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            ) : null}
            {mode === "line" ? (
              <path
                d={priceLinePath}
                fill="none"
                stroke="var(--color-brand-bright)"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
                data-testid="intraday-price-line"
                data-open-source={
                  auctionPrice != null ? "auction_09:25" : "first_bar_open"
                }
              />
            ) : (
              bars.map((bar) => {
                const x = intradayTimestampToX(
                  bar.timestamp,
                  geom.price,
                  xPad
                );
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
                return (
                  <g
                    key={`ic-${bar.timestamp}`}
                    data-testid="intraday-candle"
                    data-bar-time={bar.time}
                    data-bar-timestamp={bar.timestamp}
                    data-candle-kind={kind}
                    data-candle-x={x.toFixed(2)}
                    data-candle-width={candleWidth.toFixed(3)}
                    data-candle-close-y={priceToY(bar.close, scale, geom.price).toFixed(2)}
                  >
                    <line
                      x1={x}
                      x2={x}
                      y1={yHigh}
                      y2={yLow}
                      stroke={color}
                      strokeWidth="1"
                    />
                    {doji ? (
                      <line
                        x1={x - candleWidth / 2}
                        x2={x + candleWidth / 2}
                        y1={yOpen}
                        y2={yOpen}
                        stroke={color}
                        strokeWidth="1.4"
                      />
                    ) : (
                      <rect
                        x={x - candleWidth / 2}
                        y={Math.min(yOpen, yClose)}
                        width={candleWidth}
                        height={Math.max(1, Math.abs(yOpen - yClose))}
                        fill={up ? "var(--color-panel)" : color}
                        stroke={color}
                        strokeWidth="1"
                      />
                    )}
                  </g>
                );
              })
            )}

            {auctionDisplay ? (
              <circle
                data-testid="intraday-auction-open-point"
                cx={sessionMinuteToX(0, geom.price, xPad)}
                cy={priceToY(auctionDisplay.price, scale, geom.price)}
                r="2.5"
                fill="var(--color-warning)"
                stroke="var(--color-panel)"
                strokeWidth="1"
              />
            ) : null}
            {auctionPoint && !data?.average.connected_from_auction ? (
              <circle
                data-testid="intraday-auction-avg-point"
                cx={sessionMinuteToX(0, geom.price, xPad)}
                cy={priceToY(auctionPoint.value, scale, geom.price)}
                r="2.4"
                fill="var(--color-warning)"
                stroke="var(--color-panel)"
                strokeWidth="1"
              />
            ) : null}

            {bars.map((bar, index) => {
              const x = intradayTimestampToX(
                bar.timestamp,
                geom.price,
                xPad
              );
              const displayVolume = displayedVolumeFor(index, bar.volume);
              if (displayVolume <= 0) return null;
              const volumeHeight =
                (displayVolume / maxVolume) *
                Math.max(1, geom.volume.bottom - geom.volume.top);
              const adjustedHere =
                index === 0 &&
                Boolean(firstBarDisplay?.adjusted_for_auction) &&
                Math.abs(displayVolume - bar.volume) > 1e-9;
              const volumeTitle = `成交量 ${fmtVolumeLotsFromShares(displayVolume)}（${fmtNum(displayVolume, 0)} 股）${
                adjustedHere
                  ? `；原始首根 ${fmtVolumeLotsFromShares(bar.volume)}（${fmtNum(bar.volume, 0)} 股）`
                  : ""
              }`;
              return (
                <rect
                  key={`iv-${bar.timestamp}`}
                  data-testid="intraday-volume-bar"
                  data-raw-volume={bar.volume}
                  data-display-volume={displayVolume}
                  data-adjusted={adjustedHere ? "true" : "false"}
                  x={x - volumeBarWidth / 2}
                  y={geom.volume.bottom - volumeHeight}
                  width={volumeBarWidth}
                  height={Math.max(0.5, volumeHeight)}
                  fill={volumeBarColor(bar.open, bar.close)}
                  opacity="0.7"
                >
                  <title>{volumeTitle}</title>
                </rect>
              );
            })}

            {auctionDisplay ? (() => {
              const auctionX = sessionMinuteToX(0, geom.price, xPad);
              const auctionHeight =
                (auctionDisplay.shares / maxVolume) *
                Math.max(1, geom.volume.bottom - geom.volume.top);
              const auctionWidth = isOneMin
                ? Math.max(
                    compact ? 0.9 : 1.2,
                    Math.min(candleWidth * 1.5, barSpacing * 0.85)
                  )
                : Math.max(3.5, candleWidth * 1.15);
              const auctionTitle = `集合竞价 ${auctionDisplay.auction_time ?? "09:25"}（绘制于 09:30） 价 ¥${fmtNum(auctionDisplay.price)} 量 ${fmtVolumeLotsFromShares(auctionDisplay.shares)}（${fmtNum(auctionDisplay.shares, 0)} 股） 额 ¥${fmtNum(auctionDisplay.amount)} · ${auctionDisplay.display_note}`;
              return (
                <g
                  data-testid="intraday-auction-volume"
                  data-auction-time={auctionDisplay.auction_time ?? ""}
                  data-draw-time="09:30"
                  data-auction-price={auctionDisplay.price}
                  data-auction-shares={auctionDisplay.shares}
                  data-auction-amount={auctionDisplay.amount}
                  data-overlap-status={auctionDisplay.overlap_status}
                  data-display-note={auctionDisplay.display_note}
                  tabIndex={0}
                  role="img"
                  aria-label={auctionTitle}
                  onPointerEnter={() => setHoverAuction(true)}
                  onFocus={() => setHoverAuction(true)}
                  onBlur={() => setHoverAuction(false)}
                  style={{ cursor: "pointer", outline: "none" }}
                >
                  <title>{auctionTitle}</title>
                  <rect
                    data-testid="intraday-auction-volume-bar"
                    x={auctionX - auctionWidth / 2}
                    y={geom.volume.bottom - auctionHeight}
                    width={auctionWidth}
                    height={Math.max(1, auctionHeight)}
                    rx="1"
                    fill="var(--color-warning)"
                    stroke="var(--color-warning)"
                    opacity="0.9"
                  />
                </g>
              );
            })() : null}

            {hoverX != null ? (
              <line
                data-testid="intraday-hover-crosshair"
                x1={hoverX}
                x2={hoverX}
                y1={geom.price.top}
                y2={geom.volume.bottom}
                stroke="var(--color-hairline-2)"
                strokeWidth="1"
              />
            ) : null}

            {/* 盘中 B/S：锚点直接落在价格曲线（或包含时间戳的5分K）上 */}
            {markerPositions.map((item) => {
              const {
                marker,
                anchorX,
                anchorY,
                anchorPrice,
                anchorBarTime,
                anchorBarTimestamp,
                side,
                labelX,
                labelY,
              } = item;
              const color =
                side === "BUY" ? "var(--color-up)" : "var(--color-down)";
              const label = side === "BUY" ? "B" : "S";
              const isActive = activeMarkerId === marker.id;
              const isHover = hoverMarkerId === marker.id;
              const stemY = side === "BUY" ? labelY + 7 : labelY - 7;
              return (
                <g
                  key={`im-${marker.id}`}
                  data-testid={`intraday-marker-${side}`}
                  data-marker-id={marker.id}
                  data-marker-date={marker.date}
                  data-marker-price={marker.price ?? ""}
                  data-fill-price={marker.price ?? ""}
                  data-anchor-mode={mode}
                  data-anchor-x={anchorX.toFixed(2)}
                  data-anchor-y={anchorY.toFixed(2)}
                  data-anchor-price={anchorPrice.toFixed(4)}
                  data-anchor-bar-time={anchorBarTime ?? ""}
                  data-anchor-bar-timestamp={anchorBarTimestamp ?? ""}
                  data-marker-label-x={labelX.toFixed(2)}
                  data-marker-label-y={labelY.toFixed(2)}
                  tabIndex={0}
                  role="button"
                  aria-label={`${label} ${marker.date} ${marker.time_label ?? "仅日期"} ${uiResShort}图锚点，实际成交价 ¥${marker.price ?? "未知"}`}
                  onClick={(event) => {
                    event.stopPropagation();
                    setActiveMarkerId(marker.id);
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
                      setActiveMarkerId(marker.id);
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
                    data-testid="intraday-marker-stem"
                    x1={labelX}
                    y1={stemY}
                    x2={anchorX}
                    y2={anchorY}
                    stroke={color}
                    strokeWidth="1.3"
                  />
                  <circle
                    data-testid={`intraday-marker-dot-${side}`}
                    cx={anchorX}
                    cy={anchorY}
                    r="2.6"
                    fill={color}
                    stroke="var(--color-panel)"
                    strokeWidth="1"
                  />
                  <rect
                    data-testid="intraday-marker-label"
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
            })}

            {INTRADAY_TIME_TICKS.map((tick) => {
              const x = sessionMinuteToX(tick.minute, geom.price, xPad);
              const anchor =
                tick.minute === 0
                  ? "start"
                  : tick.minute === 240
                    ? "end"
                    : "middle";
              return (
                <text
                  key={`it-${tick.minute}`}
                  x={x}
                  y={geom.timeAxisY}
                  textAnchor={anchor}
                  fontSize={metrics.tickFont}
                  style={{ fill: "var(--color-ink-3)" }}
                >
                  {tick.label}
                </text>
              );
            })}
          </svg>
        )}
      </div>

      {date && dates.length > 0 ? (
        <div
          className="flex items-center justify-between gap-2"
          data-testid="intraday-day-nav"
        >
          <button
            type="button"
            data-testid="intraday-prev-day"
            aria-label={
              prevDate
                ? `前一个可用交易日 ${prevDate}`
                : "已到最早可用交易日"
            }
            disabled={!prevDate}
            onClick={() => prevDate && onSelectDate(prevDate)}
            className="rounded-md border border-hairline bg-panel px-2.5 py-1 text-caption text-ink hover:bg-hover disabled:cursor-not-allowed disabled:opacity-40"
          >
            ‹ 前一天
          </button>
          <span className="hidden text-[11px] text-ink-3 sm:inline">
            仅前后可用交易日
          </span>
          <button
            type="button"
            data-testid="intraday-next-day"
            aria-label={
              nextDate
                ? `后一个可用交易日 ${nextDate}`
                : "已到最晚可用交易日"
            }
            disabled={!nextDate}
            onClick={() => nextDate && onSelectDate(nextDate)}
            className="rounded-md border border-hairline bg-panel px-2.5 py-1 text-caption text-ink hover:bg-hover disabled:cursor-not-allowed disabled:opacity-40"
          >
            后一天 ›
          </button>
        </div>
      ) : null}

      {dayOnlyMarkers.length > 0 ? (
        <div
          className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md border border-warning-line bg-warning-soft px-2.5 py-1 text-caption text-warning-text"
          data-testid="intraday-day-only-markers"
          data-marker-ids={dayOnlyMarkers.map((marker) => marker.id).join(",")}
        >
          <span className="font-semibold">当日级别买卖点（无精确盘中时间）：</span>
          {dayOnlyMarkers.map((marker) => (
            <button
              key={marker.id}
              type="button"
              className="inline-flex items-center gap-1 rounded px-1 py-0.5 hover:bg-hover"
              data-marker-id={marker.id}
              onClick={() => setActiveMarkerId(marker.id)}
            >
              <Badge tone={marker.side === "BUY" ? "up" : "down"}>
                {marker.side === "BUY" ? "B" : "S"}
              </Badge>
              <span className="num">
                {marker.price_known && marker.price != null
                  ? `¥${fmtNum(marker.price)}`
                  : "价格未知"}
              </span>
              <span>{markerPrecisionShort(marker)}</span>
            </button>
          ))}
        </div>
      ) : null}

      <details
        className="rounded-md border border-hairline bg-panel-2"
        data-testid="selected-day-details"
      >
        <summary className="flex h-[32px] cursor-pointer select-none items-center px-2.5 text-caption font-medium text-ink">
          <span className="truncate">
            选定日 {date ?? "—"} 买卖点明细（
            {hasPlotData || (!isLoading && !currentError && data)
              ? `${markers.length} 笔`
              : isLoading
                ? "加载中…"
                : "不可用"}
            ）
          </span>
        </summary>
        <div className="space-y-1.5 border-t border-hairline p-2.5">
          {hasPlotData || (!isLoading && !currentError && data) ? (
            <>
              <div className="text-[11px] text-ink-3">
                明细展示实际未复权成交；{resLabelText}图上的 B/S 仅锚定显示曲线/K线，不改变成交记录
              </div>
              <PositionMarkerList
                markers={markers}
                title={`${date ?? "选定日"} 买卖点明细`}
                emptyText="该交易日无买卖点"
                highlightId={activeMarkerId}
                showHeader={false}
              />
            </>
          ) : (
            <>
              <div className="text-[11px] text-ink-3">
                {isLoading
                  ? `正在加载 ${date ?? "—"} 的 1 分钟行情与买卖点…`
                  : currentError
                    ? "行情加载失败，暂无买卖点明细"
                    : `该交易日暂无可用 ${uiResLabelText}行情与明细`}
              </div>
              {isLoading ? (
                <Skeleton className="h-10 w-full rounded-lg" />
              ) : null}
            </>
          )}
        </div>
      </details>

      <details
        className="rounded-md border border-hairline bg-panel-2"
        data-testid="intraday-provenance-details"
      >
        <summary className="flex h-[32px] cursor-pointer select-none items-center px-2.5 text-caption font-medium text-ink">
          <span className="truncate">
            {uiResShort}数据来源、前收与均价口径
            {data ? "" : isLoading ? "（加载中…）" : "（不可用）"}
          </span>
        </summary>
        <div className="space-y-1 border-t border-hairline px-2.5 py-2 text-caption text-ink-2">
          {data ? (
            <>
              {data.resolution_fallback?.used ? (
                <div
                  className="rounded border border-warning-line bg-warning-soft px-2 py-1 text-warning-text"
                  data-testid="intraday-resolution-fallback-note"
                >
                  5分 · 分钟数据不可用：已回退实际 {data.resolution}（原因
                  {data.resolution_fallback.reason}
                  {data.resolution_fallback.detail
                    ? ` / ${data.resolution_fallback.detail}`
                    : ""}
                  ）
                </div>
              ) : null}
              <div>
                {resShort}来源（未复权）：
                <span className="font-mono">
                  {data.provenance.market.source}
                </span>
                {" · "}
                {provenanceText(data.provenance.market)}
              </div>
              <div>
                分辨率：{data.resolution} · 完整 {expectedBarCount} 根：
                {data.coverage.complete ? "是" : "否"} · 命名缓存状态：
                {data.coverage.named_cache_status ?? "无"}
              </div>
              <div>
                {data.previous_close.label}：
                {data.previous_close.value != null
                  ? fmtNum(data.previous_close.value)
                  : "不可用"}
                {data.previous_close.date
                  ? `（${data.previous_close.date} 未复权收盘）`
                  : ""}
                {" · "}
                {data.previous_close.note}
              </div>
              <div>
                {data.average.label}：
                {data.average.status === "ok" ? "可用" : "不可用"}
                {data.average.reason ? `（${data.average.reason}）` : ""}
                {data.average.note ? ` · ${data.average.note}` : ""}
              </div>
              <div>
                bar 时间口径：{data.timeframe.bar_timestamp} · 时区：
                {data.timeframe.timezone} · 区间：
                {data.timeframe.sessions
                  .map((session) => `${session.start}-${session.end}`)
                  .join(" / ")}
              </div>
              <div>
                日K可视化口径（仅用于上图）：
                {data.provenance.qfq.label} · 来源：
                <span className="font-mono">{data.provenance.qfq.source}</span>
                {" · "}adjust=
                <span className="font-mono">{data.provenance.qfq.adjust}</span>
                {" · "}缓存命中：
                {data.provenance.qfq.cache_hit ? "是" : "否"}
              </div>
              <div
                className="space-y-1 rounded-md border border-hairline bg-panel px-2 py-1.5"
                data-testid="intraday-opening-auction-provenance"
              >
                <div>
                  09:25 集合竞价：{data.opening_auction.available
                    ? `${data.opening_auction.display?.label ?? "可用"} · 价 ¥${fmtNum(data.opening_auction.display?.price ?? null)} · ${fmtNum(data.opening_auction.display?.lots ?? null, 0)} 手 = ${fmtNum(data.opening_auction.display?.shares ?? null, 0)} 股 · 额 ¥${fmtNum(data.opening_auction.display?.amount ?? null)}`
                    : `不可用（${data.opening_auction.status}${data.opening_auction.evidence?.reason ? ` / ${data.opening_auction.evidence.reason}` : ""}）`}
                </div>
                <div>
                  证据：状态={data.opening_auction.evidence?.status ?? "—"} · 读取={data.opening_auction.evidence?.source ?? "—"}
                  {data.opening_auction.evidence?.origin
                    ? ` · 原始来源=${data.opening_auction.evidence.origin}`
                    : ""}
                  {" · "}缓存命中=
                  {data.opening_auction.evidence?.cache_hit ? "是" : "否"}
                  {data.opening_auction.record?.time
                    ? ` · 记录时间=${data.opening_auction.record.time}`
                    : ""}
                  {data.opening_auction.cross_check
                    ? ` · 原始开盘核对=${data.opening_auction.cross_check.status}`
                    : ""}
                </div>
                <div>
                  重叠判定：{data.opening_auction.overlap.status}（
                  {data.opening_auction.overlap.reason ?? "—"}）
                  {data.opening_auction.overlap.inputs
                    ? ` · 日量=${fmtNum(data.opening_auction.overlap.inputs.daily_volume as number | null, 0)} 日额=${fmtNum(data.opening_auction.overlap.inputs.daily_amount as number | null)} {String(data.opening_auction.overlap.inputs.bar_count ?? expectedBarCount)}根量=${fmtNum(data.opening_auction.overlap.inputs.bars_volume as number | null, 0)} {String(data.opening_auction.overlap.inputs.bar_count ?? expectedBarCount)}根额=${fmtNum(data.opening_auction.overlap.inputs.bars_amount as number | null)}`
                    : ""}
                </div>
                {data.display_first_bar ? (
                  <div>
                    首根 {resLabelText}展示量/额：
                    {fmtVolumeLotsFromShares(data.display_first_bar.display_volume)}（
                    {fmtNum(data.display_first_bar.display_volume, 0)} 股）/ ¥
                    {fmtNum(data.display_first_bar.display_amount)}
                    {data.display_first_bar.adjusted_for_auction
                      ? `（已拆分竞价；原始 ${fmtVolumeLotsFromShares(data.display_first_bar.raw_volume)} / ${fmtNum(data.display_first_bar.raw_volume, 0)} 股 / ¥${fmtNum(data.display_first_bar.raw_amount)}）`
                      : `（保持原始；原始 ${fmtVolumeLotsFromShares(data.display_first_bar.raw_volume)} / ${fmtNum(data.display_first_bar.raw_volume, 0)} 股 / ¥${fmtNum(data.display_first_bar.raw_amount)}）`}
                  </div>
                ) : null}
                <div>
                  VWAP 口径：{data.average.basis_label ?? data.average.basis}
                  {data.average.auction_point
                    ? ` · 09:30 竞价均价点 ¥${fmtNum(data.average.auction_point.value)}${data.average.connected_from_auction ? "（已接入均价线）" : "（独立点，不连线）"}`
                    : ""}
                  {data.opening_auction.display?.display_note
                    ? ` · ${data.opening_auction.display.display_note}`
                    : ""}
                </div>
                {data.opening_auction.display && bars.length > 0 &&
                Math.abs(data.opening_auction.display.price - bars[0].open) > 1e-9 ? (
                  <div data-testid="intraday-open-convention">
                    蓝线起点与 09:30 均价点采用已验证集合竞价价 ¥
                    {fmtNum(data.opening_auction.display.price)}；首根 {resLabelText}开盘价为 ¥
                    {fmtNum(bars[0].open)}（两者不同，不改动成交标记时间/价格）
                  </div>
                ) : null}
                {data.opening_auction.overlap.notes.length > 0 ? (
                  <ul className="space-y-0.5 text-[11px] text-ink-3">
                    {data.opening_auction.overlap.notes.map((note, index) => (
                      <li key={index}>{note}</li>
                    ))}
                  </ul>
                ) : null}
                {data.opening_auction.notes.length > 0 ? (
                  <ul className="space-y-0.5 text-[11px] text-ink-3">
                    {data.opening_auction.notes.map((note, index) => (
                      <li key={index}>{note}</li>
                    ))}
                  </ul>
                ) : null}
              </div>
              {data.provenance.market.anchor_date ? (
                <div>命名缓存锚定日：{data.provenance.market.anchor_date}</div>
              ) : null}
              {data.provenance.market.notes.length > 0 ? (
                <ul className="space-y-0.5 text-ink-3">
                  {data.provenance.market.notes.map((note, index) => (
                    <li key={index}>{note}</li>
                  ))}
                </ul>
              ) : null}
              {data.provenance.legs.notes.length > 0 ? (
                <ul className="space-y-0.5 text-ink-3">
                  {data.provenance.legs.notes.map((note, index) => (
                    <li key={index}>{note}</li>
                  ))}
                </ul>
              ) : null}
            </>
          ) : (
            <>
              <div className="text-[11px] text-ink-3">
                {isLoading
                  ? `正在加载 ${date ?? "—"} 的 1 分钟数据来源与前收/均价口径…`
                  : "暂无可用分时行情来源与前收/均价口径"}
              </div>
              {isLoading ? (
                <Skeleton className="h-10 w-full rounded-lg" />
              ) : null}
            </>
          )}
        </div>
      </details>
    </div>
  );
}

// 供测试/调试使用的纯格式化辅助
export function intradayBarTimeLabel(bar: PositionChartIntradayBar): string {
  return bar.time || formatShanghaiHm(bar.timestamp);
}
