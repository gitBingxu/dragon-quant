import { useEffect, useMemo, useRef, useState } from "react";
import type {
  AccountSnapshot,
  AccountTrade,
  BenchmarkAnalysis,
  SameStartBenchmark,
} from "../../api/account";
import { EmptyState } from "../../components/EmptyState";
import { HintIcon } from "../../components/HintIcon";
import { Section } from "../../components/Section";
import { Badge } from "../../components/Badge";
import { fmtMoney, fmtNum, fmtPct, pnlClass } from "../../lib/format";
import { EquityChart } from "./EquityChart";
import { EquityDataTable } from "./EquityDataTable";
import { BENCH_COLOR, BENCH_DASH, segmentColor } from "./equityTheme";

function fmtSignedPoints(value: number | null): string {
  if (value == null) return "—";
  return `${value >= 0 ? "+" : ""}${value.toFixed(2)} 个百分点`;
}

export function EquityCurve({
  data,
  sameStart,
  sameStartDisplay = [],
  benchmarkMeta = null,
  trades = [],
  benchmarkLoading = false,
  benchmarkSource = "tdx",
  onBenchmarkSourceChange,
}: {
  data: AccountSnapshot[];
  sameStart: SameStartBenchmark;
  benchmarkMeta?: BenchmarkAnalysis | null;
  sameStartDisplay?: Array<{
    trade_date: string;
    sameStartAccountPct: number | null;
    benchmarkCumulativeReturn: number | null;
    relativePct: number | null;
  }>;
  trades?: AccountTrade[];
  benchmarkLoading?: boolean;
  benchmarkSource?: "local" | "tdx";
  onBenchmarkSourceChange?: (source: "local" | "tdx") => void;
}) {
  const [showTable, setShowTable] = useState(false);
  const [showBenchmark, setShowBenchmark] = useState(true);
  const [selectedDate, setSelectedDate] = useState<string | null>(null);
  const detailRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (detailRef.current) detailRef.current.scrollTop = 0;
  }, [selectedDate]);
  const last = data[data.length - 1] ?? null;
  const selected = useMemo(
    () => data.find((row) => row.trade_date === selectedDate) ?? null,
    [data, selectedDate]
  );
  const dayTrades = useMemo(
    () => (selectedDate ? trades.filter((row) => row.trade_date === selectedDate) : []),
    [trades, selectedDate]
  );
  const sameStartResolved: SameStartBenchmark =
    sameStart ?? {
      available: false,
      reason: "missing_data",
      firstDate: null,
      lastDate: null,
      firstEquity: null,
      firstClose: null,
      lastClose: null,
      points: [],
      forwardFillSuspected: false,
      disclosure: "",
    };
  const benchmarkReady =
    sameStartResolved.available && sameStartResolved.points.length > 0;
  const benchByDate = useMemo(
    () =>
      new Map(
        (benchmarkReady ? sameStartResolved.points : []).map((point) => [
          point.trade_date,
          point,
        ])
      ),
    [benchmarkReady, sameStartResolved.points]
  );
  const displayByDate = useMemo(
    () =>
      new Map(
        sameStartDisplay.map((row) => [row.trade_date, row])
      ),
    [sameStartDisplay]
  );
  const selectedBench = selected ? benchByDate.get(selected.trade_date) ?? null : null;
  const selectedDisplay = selected ? displayByDate.get(selected.trade_date) ?? null : null;
  const selectedSameStartPct = selectedDisplay?.sameStartAccountPct ?? null;
  const selectedRelativePct = selectedDisplay?.relativePct ?? null;
  const disclosure = `${sameStartResolved.disclosure} 账户主线按原批次累计收益着色（正收益红色、负收益绿色、零收益灰色）；基准为灰色虚线，回撤为下方独立面积图。`;

  return (
    <Section
      title={
        <span className="inline-flex items-center gap-1.5">
          权益与回撤
          <HintIcon label="权益与基准口径说明" align="start">
            {disclosure}
          </HintIcon>
        </span>
      }
      descriptionClassName="hidden sm:block"
      right={
        <div className="flex flex-wrap items-center justify-end gap-2">
          <div className="seg" role="group" aria-label="基准数据来源">
            <button
              type="button"
              className="seg-item"
              aria-label="本地只读基准"
              title="本地只读基准（不触网）"
              data-active={benchmarkSource === "local"}
              aria-pressed={benchmarkSource === "local"}
              onClick={() => onBenchmarkSourceChange?.("local")}
            >
              <span className="hidden sm:inline">本地只读</span>
              <span className="sm:hidden">本地</span>
            </button>
            <button
              type="button"
              className="seg-item"
              aria-label="显式 TDX 基准"
              title="显式 TDX 基准（联网读取不复权指数真实收盘）"
              data-active={benchmarkSource === "tdx"}
              aria-pressed={benchmarkSource === "tdx"}
              onClick={() => onBenchmarkSourceChange?.("tdx")}
            >
              <span className="hidden sm:inline">显式 TDX 基准</span>
              <span className="sm:hidden">TDX</span>
            </button>
          </div>
          <div className="seg" role="group" aria-label="图表基准显示">
            <button
              type="button"
              className="seg-item"
              aria-label="同起点基准"
              data-active={showBenchmark}
              aria-pressed={showBenchmark}
              onClick={() => setShowBenchmark(true)}
            >
              <span className="hidden sm:inline">同起点基准</span>
              <span className="sm:hidden">同起点</span>
            </button>
            <button
              type="button"
              className="seg-item"
              aria-label="仅账户权益"
              data-active={!showBenchmark}
              aria-pressed={!showBenchmark}
              onClick={() => setShowBenchmark(false)}
            >
              <span className="hidden sm:inline">仅账户权益</span>
              <span className="sm:hidden">仅权益</span>
            </button>
          </div>
          <button
            type="button"
            className="btn btn-subtle btn-sm hidden sm:inline-flex"
            onClick={() => setShowTable((prev) => !prev)}
          >
            {showTable ? "隐藏数据表" : "数据表"}
          </button>
        </div>
      }
    >
      {data.length === 0 ? (
        <EmptyState title="暂无快照数据" description="运行一次回测后展示权益与回撤曲线。" />
      ) : (
        <>
          <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-caption text-ink-2">
            <Legend color={segmentColor("up")} label="账户盈利" />
            <Legend color={segmentColor("down")} label="账户亏损" />
            {showBenchmark && benchmarkReady ? (
              <Legend
                color={BENCH_COLOR}
                label="上证基准（灰虚线·同首日归一）"
                dashed
              />
            ) : null}
            {benchmarkLoading ? (
              <span role="status">正在读取上证基准…</span>
            ) : !benchmarkReady ? (
              <span className="text-caption text-warning">
                基准来源：
                {benchmarkMeta?.source === "tdx" ? "显式 TDX" : "本地只读"}；
                {benchmarkMeta?.available
                  ? "指数缺日不向前填充，首末缺失时不输出差值。"
                  : benchmarkMeta?.detail ||
                    benchmarkMeta?.reason ||
                    "基准数据不足，不展示差额。"}
              </span>
            ) : null}
            {last ? (
              <>
                <span className="hidden text-caption text-ink-3 sm:inline">
                  最新权益{" "}
                  <span className="num text-ink">{fmtMoney(last.total_equity)}</span>
                </span>
                <span className="hidden text-caption text-ink-3 sm:inline">
                  回撤 <span className="num text-down">{fmtPct(last.drawdown)}</span>
                </span>
              </>
            ) : null}
          </div>
          <EquityChart
            data={data}
            benchmark={showBenchmark && benchmarkReady ? sameStartResolved.points : []}
            onSelectDate={setSelectedDate}
          />
          <div
            ref={detailRef}
            role="region"
            aria-label="当日权益与交易"
            tabIndex={0}
            className="mt-3 grid h-52 min-w-0 content-start gap-2 overflow-y-auto rounded-lg border border-hairline bg-raise px-3.5 py-3 sm:h-36 [scrollbar-gutter:stable]"
          >
            {selected ? (
              <>
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-caption text-ink-2">
                  <Badge tone="outline">{selected.trade_date}</Badge>
                  <span>
                    总权益 <span className="num text-ink">{fmtMoney(selected.total_equity)}</span>
                  </span>
                  <span>
                    当日收益{" "}
                    <span className={`num ${pnlClass(selected.daily_return)}`}>
                      {fmtPct(selected.daily_return)}
                    </span>
                  </span>
                  <span>
                    原批次累计{" "}
                    <span className={`num ${pnlClass(selected.cumulative_return)}`}>
                      {fmtPct(selected.cumulative_return)}
                    </span>
                  </span>
                  <span>
                    同起点账户{" "}
                    <span className={`num ${pnlClass(selectedSameStartPct)}`}>
                      {fmtPct(selectedSameStartPct)}
                    </span>
                  </span>
                  <span>
                    同起点基准{" "}
                    <span className="num text-ink-2">
                      {fmtPct(selectedBench?.cumulative_return ?? null)}
                    </span>
                  </span>
                  <span>
                    相对基准{" "}
                    <span className={`num ${pnlClass(selectedRelativePct)}`}>
                      {fmtSignedPoints(selectedRelativePct)}
                    </span>
                  </span>
                  <span>
                    回撤 <span className="num text-down">{fmtPct(selected.drawdown)}</span>
                  </span>
                </div>
                <div className="text-caption text-ink-2">
                  当日交易（{dayTrades.length} 笔）：
                  {dayTrades.length === 0 ? (
                    <span className="text-ink-3">无交割，持仓/空仓见决策时间线</span>
                  ) : (
                    <ul className="mt-1 grid gap-1">
                      {dayTrades.map((trade, index) => (
                        <li
                          key={`${trade.trade_date}-${trade.code}-${trade.side}-${index}`}
                          className="flex flex-wrap items-center gap-2"
                        >
                          <Badge tone={trade.side === "BUY" ? "up" : "down"}>
                            {trade.side === "BUY" ? "买入" : "卖出"}
                          </Badge>
                          <span className="num text-ink-3">{trade.code}</span>
                          <span className="text-ink">{trade.name}</span>
                          <span className="num">
                            {fmtNum(trade.price)} × {trade.qty}
                          </span>
                          <span className="num text-ink-3">
                            {fmtMoney(trade.amount)}
                          </span>
                          <span className={`num ${pnlClass(trade.realized_pnl)}`}>
                            {fmtMoney(trade.realized_pnl)}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </>
            ) : (
              <p className="text-caption text-ink-3">
                鼠标悬停或触控/键盘移动读数；点击图表锁定当日并查看对应交易，Escape 解除。
              </p>
            )}
          </div>
        </>
      )}
      {showTable ? (
        <EquityDataTable
          data={data}
          benchmark={benchmarkReady ? sameStartResolved.points : []}
          sameStartDisplay={sameStartDisplay}
        />
      ) : null}
    </Section>
  );
}

function Legend({
  color,
  label,
  dashed = false,
}: {
  color: string;
  label: string;
  dashed?: boolean;
}) {
  return (
    <span className="inline-flex items-center gap-1.5 text-caption text-ink-2">
      {dashed ? (
        <svg width="18" height="4" aria-hidden="true">
          <line
            x1="0"
            y1="2"
            x2="18"
            y2="2"
            stroke={color}
            strokeWidth="1.8"
            strokeDasharray={BENCH_DASH}
          />
        </svg>
      ) : (
        <span className="h-[2px] w-3.5 rounded-full" style={{ background: color }} />
      )}
      {label}
    </span>
  );
}
