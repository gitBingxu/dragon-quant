import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import type { AccountPosition } from "../../api/account";
import {
  fetchAccountPositionChart,
  type PositionChartDailyResponse,
  type PositionChartQuery,
} from "../../api/account";
import { Badge } from "../../components/Badge";
import { IconX } from "../../components/icons";
import { fmtPct, pnlClass } from "../../lib/format";
import { PositionDailyChart } from "./PositionDailyChart";
import { PositionIntradayChart } from "./PositionIntradayChart";
import { PositionMarkerList } from "./PositionMarkerList";

type DailyState =
  | { status: "loading" }
  | { status: "success"; data: PositionChartDailyResponse }
  | { status: "error"; error: string };

export function PositionChartPopover({
  runId,
  position,
  onClose,
}: {
  runId: number;
  position: AccountPosition;
  onClose: () => void;
}) {
  const query: PositionChartQuery = useMemo(
    () => ({
      run_id: runId,
      code: position.code,
      entry_date: position.entry_date,
      exit_date: position.exit_date,
    }),
    [runId, position.code, position.entry_date, position.exit_date]
  );
  const [attempt, setAttempt] = useState(0);
  const [dailyState, setDailyState] = useState<DailyState>({
    status: "loading",
  });
  const [selectedDate, setSelectedDate] = useState<string | null>(null);
  const [chartWidth, setChartWidth] = useState(0);
  const panelRef = useRef<HTMLDivElement>(null);
  const chartAreaRef = useRef<HTMLDivElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    const previous =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    panelRef.current?.focus();
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = previousOverflow;
      if (previous && document.contains(previous)) {
        previous.focus();
      }
    };
  }, []);

  useLayoutEffect(() => {
    const element = chartAreaRef.current;
    if (!element) return;
    const update = () => {
      setChartWidth(Math.round(element.clientWidth));
    };
    update();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", update);
      return () => window.removeEventListener("resize", update);
    }
    const observer = new ResizeObserver(update);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    setDailyState({ status: "loading" });
    setSelectedDate(null);
    fetchAccountPositionChart(query, controller.signal)
      .then((data) => {
        if (cancelled) return;
        setDailyState({ status: "success", data });
        const preferred =
          data.daily.selected_date ?? data.daily.bars[0]?.date ?? null;
        setSelectedDate(preferred);
      })
      .catch((error: unknown) => {
        if (cancelled) return;
        const name =
          typeof error === "object" && error !== null && "name" in error
            ? String((error as { name?: unknown }).name)
            : "";
        if (name === "AbortError") return;
        setDailyState({
          status: "error",
          error: error instanceof Error ? error.message : String(error),
        });
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [query, attempt]);

  const retryDaily = useCallback(() => {
    setAttempt((value) => value + 1);
  }, []);

  const dailyView = useMemo(() => {
    if (dailyState.status !== "success") return null;
    return { ...dailyState.data.daily, selected_date: selectedDate };
  }, [dailyState, selectedDate]);

  const fallbackMarkers = useMemo(() => {
    if (dailyState.status !== "success" || !selectedDate) return [];
    return dailyState.data.daily.markers.filter(
      (marker) => marker.date === selectedDate
    );
  }, [dailyState, selectedDate]);

  const dailyDates = useMemo(() => {
    if (dailyState.status !== "success") return [];
    return dailyState.data.daily.bars
      .map((bar) => bar.date)
      .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  }, [dailyState]);

  const titleId = `position-chart-title-${runId}-${position.code}-${position.entry_date}`;
  const meta =
    dailyState.status === "success" ? dailyState.data.position : null;
  const effectiveWidth = chartWidth || 920;

  return (
    <div className="fixed inset-0 z-50 grid place-items-center p-4">
      <div
        className="absolute inset-0 bg-scrim backdrop-blur-[2px]"
        onClick={onClose}
        aria-hidden="true"
        data-testid="position-chart-backdrop"
      />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        data-testid="position-chart-popover"
        className="relative z-10 flex w-full flex-col overflow-hidden rounded-xl border border-hairline bg-panel outline-none"
        style={{
          maxWidth: "min(960px, calc(100vw - 2rem))",
          height: "min(940px, calc(100dvh - 2rem))",
          maxHeight: "calc(100dvh - 2rem)",
          boxShadow: "var(--shadow-overlay)",
        }}
      >
        <header className="flex shrink-0 items-start justify-between gap-3 border-b border-hairline px-4 py-2 sm:px-5">
          <div className="min-w-0">
            <div
              id={titleId}
              className="flex flex-wrap items-center gap-2 text-body font-semibold text-ink"
            >
              <span className="truncate">
                {position.name || meta?.name || position.code}
              </span>
              <span className="num text-caption font-normal text-ink-2">
                {position.code}
              </span>
              {position.inherited || meta?.inherited ? (
                <Badge tone="outline">继承持仓</Badge>
              ) : null}
            </div>
            <div className="mt-0.5 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-caption text-ink-2">
              <span>
                <span className="num">{position.entry_date}</span> 买 →{" "}
                <span className="num">{position.exit_date}</span> 卖
              </span>
              <span>
                收益{" "}
                <span className={`num ${pnlClass(position.realized_return)}`}>
                  {fmtPct(position.realized_return)}
                </span>
              </span>
              <span>持有 {position.hold_days} 天</span>
              <span>
                买/卖价 <span className="num">{position.entry_price}</span> /{" "}
                <span className="num">{position.exit_price}</span>
              </span>
            </div>
          </div>
          <button
            type="button"
            className="icon-btn shrink-0"
            onClick={onClose}
            aria-label="关闭买卖点图"
            data-testid="position-chart-close"
          >
            <IconX size={16} />
          </button>
        </header>

        <div
          className="min-h-0 flex-1 overflow-y-auto px-4 py-2 sm:px-5"
          data-testid="position-chart-body"
        >
          <div ref={chartAreaRef} className="min-w-0 space-y-1.5">
            <section aria-label="日K与买卖点" className="min-w-0">
              {dailyState.status === "loading" ? (
                <div
                  className="flex min-h-[200px] items-center justify-center rounded-lg border border-hairline bg-panel-2 text-body text-ink-2"
                  aria-busy="true"
                  data-testid="daily-loading"
                >
                  正在加载日K与买卖点…
                </div>
              ) : null}
              {dailyState.status === "error" ? (
                <div
                  className="space-y-1.5 rounded-md border border-danger-line bg-danger-soft px-3 py-2 text-caption text-danger-text"
                  role="alert"
                  data-testid="daily-error"
                >
                  <div>日K/买卖点加载失败：{dailyState.error}</div>
                  <button
                    type="button"
                    className="rounded-md border border-hairline bg-panel px-2.5 py-1 text-caption text-ink hover:bg-hover"
                    onClick={retryDaily}
                  >
                    重试加载日K
                  </button>
                </div>
              ) : null}
              {dailyState.status === "success" && dailyView ? (
                <PositionDailyChart
                  width={effectiveWidth}
                  daily={dailyView}
                  position={dailyState.data.position}
                  qfq={dailyState.data.provenance.qfq}
                  onSelectDate={setSelectedDate}
                />
              ) : null}
            </section>

            {dailyState.status === "success" ? (
              <section
                aria-label="选定日5分钟走势与买卖点"
                className="min-w-0"
              >
                {selectedDate ? (
                  <PositionIntradayChart
                    width={effectiveWidth}
                    query={query}
                    date={selectedDate}
                    fallbackMarkers={fallbackMarkers}
                    dates={dailyDates}
                    onSelectDate={setSelectedDate}
                  />
                ) : (
                  <div className="text-caption text-ink-2">
                    当前日K窗口没有可选交易日，无法加载 5 分钟图。
                  </div>
                )}
              </section>
            ) : null}
          </div>

          {dailyState.status === "success" ? (
            <div className="mt-2 space-y-1.5">
              <details
                className="rounded-md border border-hairline bg-panel-2"
                data-testid="lifecycle-details"
              >
                <summary className="cursor-pointer select-none px-2.5 py-1.5 text-caption font-medium text-ink">
                  全部生命周期买卖点明细（{dailyState.data.daily.markers.length}{" "}
                  笔）
                </summary>
                <div className="space-y-1.5 border-t border-hairline p-2.5">
                  <div className="text-[11px] text-ink-3">
                    日K为前复权（QFQ）；B/S 仅按成交日期标注于蜡烛，不把实际未复权成交价映射到前复权轴；以下明细展示实际未复权成交。
                  </div>
                  <PositionMarkerList
                    markers={dailyState.data.daily.markers}
                    title="买卖点明细（全部生命周期成交）"
                    emptyText="该生命周期无买卖点记录"
                    showHeader={false}
                  />
                </div>
              </details>

              <details
                className="rounded-md border border-hairline bg-panel-2"
                data-testid="daily-provenance-details"
              >
                <summary className="cursor-pointer select-none px-2.5 py-1.5 text-caption font-medium text-ink">
                  日K前复权来源、均线预热与原始行情口径
                </summary>
                <div className="space-y-1 border-t border-hairline px-2.5 py-2 text-caption text-ink-2">
                  <div>
                    日K绘制口径：
                    <span className="font-mono">
                      {dailyState.data.daily.window.price_basis}
                    </span>
                    {" · "}
                    {dailyState.data.provenance.qfq.label}
                    {" · "}
                    <span className="font-mono">
                      {dailyState.data.provenance.qfq.fq_type}
                    </span>
                  </div>
                  <div>
                    QFQ provider：
                    <span className="font-mono">
                      {dailyState.data.provenance.qfq.provider}
                    </span>
                    {" · "}检索完成日：
                    {dailyState.data.provenance.qfq.retrieval_date ?? "—"}
                    {" · "}请求根数：
                    {dailyState.data.provenance.qfq.requested_days}
                    {" · "}缓存命中：
                    {dailyState.data.provenance.qfq.cache_hit ? "是" : "否"}
                    {" · "}扩展次数：
                    {dailyState.data.provenance.qfq.extended_attempts}
                  </div>
                  <div>
                    历史窗口：
                    {dailyState.data.provenance.qfq.history_window_start ?? "—"}{" "}
                    ~ {dailyState.data.provenance.qfq.history_window_end ?? "—"}
                    {" · "}返回历史：
                    {dailyState.data.provenance.qfq.history_start ?? "—"} ~{" "}
                    {dailyState.data.provenance.qfq.history_end ?? "—"}
                    {" · "}图表首根前历史{" "}
                    {dailyState.data.provenance.qfq.warmup_bars_before_earliest}{" "}
                    根（MA60 预热需{" "}
                    {dailyState.data.provenance.qfq.warmup_required_before_earliest}{" "}
                    根）
                  </div>
                  <div>
                    日K窗口（不复权日历/覆盖判定）：前{" "}
                    {dailyState.data.daily.window.pre_available}/
                    {dailyState.data.daily.window.pre_requested} 根（历史共{" "}
                    {dailyState.data.daily.window.pre_total}）· 生命周期{" "}
                    {dailyState.data.daily.coverage.lifecycle_bar_count} 根 · 后{" "}
                    {dailyState.data.daily.window.post_available}/
                    {dailyState.data.daily.window.post_requested} 根（历史共{" "}
                    {dailyState.data.daily.window.post_total}）· 覆盖状态：
                    <span className="font-mono">
                      {dailyState.data.daily.coverage.status}
                    </span>
                    {" · "}日历来源：
                    <span className="font-mono">
                      {dailyState.data.daily.coverage.calendar_source}
                    </span>
                    {dailyState.data.daily.missing_lifecycle_dates.length > 0
                      ? ` · 生命周期缺K：${dailyState.data.daily.missing_lifecycle_dates.join("、")}`
                      : ""}
                  </div>
                  <div>
                    原始未复权支持数据（仅用于日历/覆盖/分时前收，不用于日K绘图）：
                    <span className="font-mono">
                      {dailyState.data.provenance.market.source}
                    </span>
                    {" · "}
                    {dailyState.data.provenance.market.label}
                  </div>
                  {dailyState.data.provenance.qfq.notes.length > 0 ? (
                    <ul className="space-y-0.5 text-ink-3">
                      {dailyState.data.provenance.qfq.notes.map(
                        (note, index) => (
                          <li key={index}>{note}</li>
                        )
                      )}
                    </ul>
                  ) : null}
                  {dailyState.data.provenance.market.notes.length > 0 ? (
                    <ul className="space-y-0.5 text-ink-3">
                      {dailyState.data.provenance.market.notes.map(
                        (note, index) => (
                          <li key={index}>{note}</li>
                        )
                      )}
                    </ul>
                  ) : null}
                  {dailyState.data.provenance.legs.notes.length > 0 ? (
                    <ul className="space-y-0.5 text-ink-3">
                      {dailyState.data.provenance.legs.notes.map(
                        (note, index) => (
                          <li key={index}>{note}</li>
                        )
                      )}
                    </ul>
                  ) : null}
                </div>
              </details>
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
