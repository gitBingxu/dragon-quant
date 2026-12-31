import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  createIncrementalAccountRun,
  deleteAccountRun,
  fetchAccountAnalysis,
  fetchAccountEvents,
  fetchAllAccountRuns,
  fetchAccountSummary,
  type AccountAnalysisData,
  type AccountPosition,
  type AccountPositionStats,
  type AccountRun,
  type AccountSnapshot,
  type AccountSummary,
  type AccountTimelineEvent,
  type AccountTrade,
  type BenchmarkAnalysis,
  type BenchmarkComparison,
  type ContributionHighlights,
  type DrawdownEpisode,
  type SameStartBenchmark,
} from "../../api/account";
import { PageHeader } from "../../components/PageHeader";
import { HintIcon } from "../../components/HintIcon";
import { Badge } from "../../components/Badge";
import { CollapsibleSection } from "../../components/CollapsibleSection";
import { EmptyState } from "../../components/EmptyState";
import { Modal } from "../../components/Modal";
import { Skeleton } from "../../components/Skeleton";
import { IconPlus, IconRefresh } from "../../components/icons";
import { IconAlert } from "../../components/icons-extra";
import { AccountStats } from "./AccountStats";
import { AccountViewSkeleton } from "./AccountSkeletons";
import { EntryReasonStats } from "./EntryReasonStats";
import { EquityCurve } from "./EquityCurve";
import { CurrentPosition } from "./CurrentPosition";
import { TradesTable } from "./TradesTable";
import { PositionsTable } from "./PositionsTable";
import { AccountTimeline } from "./AccountTimeline";
import { RunPicker } from "./RunPicker";
import { CreateRunModal } from "./CreateRunModal";
import { DeleteRunModal } from "./DeleteRunModal";
import { EmptyRuns } from "./EmptyRuns";
import { ExperimentPanel } from "./ExperimentPanel";
import { RunComparePanel } from "./RunComparePanel";
import {
  AccountDiagnosis,
  ContributionSidePanel,
  DrawdownPanel,
  MonthlyReturnsPanel,
} from "./AccountDiagnosis";
import { Link, navigate, useSearchParams } from "../../router";
import {
  filterEvents,
  filterPositions,
  filterTrades,
} from "../../lib/accountCompute";
import {
  fmtDataQuality,
  fmtMoney,
  fmtPct,
  fmtPoints,
  fmtStrategyName,
  pnlClass,
} from "../../lib/format";
import { isUserStrategyRun } from "../../lib/experimentView";

const TOOLTIP = "在当前回测记录与操盘策略的基础上对增量数据执行回测";
const STORAGE_KEY = "dq.ui.account.v1";

type AccountView = "overview" | "diagnosis" | "details" | "experiments";

const VIEW_TABS: Array<{ key: AccountView; label: string }> = [
  { key: "overview", label: "表现概览" },
  { key: "diagnosis", label: "盈亏诊断" },
  { key: "details", label: "交易明细" },
  { key: "experiments", label: "对比与实验" },
];

interface DetailFilters {
  dateFrom: string;
  dateTo: string;
  code: string;
  side: string;
  reason: string;
  buyReason: string;
  sellReason: string;
  origin: string;
}

const EMPTY_FILTERS: DetailFilters = {
  dateFrom: "",
  dateTo: "",
  code: "",
  side: "",
  reason: "",
  buyReason: "",
  sellReason: "",
  origin: "",
};

const EMPTY_DRAWDOWN_EPISODE: DrawdownEpisode = {
  hasData: false,
  hasDrawdown: false,
  amountPct: null,
  peakDate: null,
  peakEquity: null,
  troughDate: null,
  troughEquity: null,
  recoveryDate: null,
  recovered: false,
  endDate: null,
  durationPeakToTroughDays: null,
  durationToRecoveryDays: null,
  peakDateUnknown: false,
  ongoing: false,
};

const EMPTY_BENCHMARK_COMPARISON: BenchmarkComparison = {
  available: false,
  reason: "missing_data",
  firstDate: null,
  lastDate: null,
  accountReturnPct: null,
  benchmarkReturnPct: null,
  diffPctPoints: null,
  startClose: null,
  endClose: null,
  forwardFillSuspected: false,
  disclosure: "基准数据暂不可用。",
};

const EMPTY_SAME_START: SameStartBenchmark = {
  available: false,
  reason: "missing_data",
  firstDate: null,
  lastDate: null,
  firstEquity: null,
  firstClose: null,
  lastClose: null,
  points: [],
  forwardFillSuspected: false,
  disclosure: "基准数据暂不可用。",
};

const EMPTY_HIGHLIGHTS: ContributionHighlights = {
  precision: "unavailable",
  note: "未提供本段归因统计",
  topPositive: null,
  topNegative: null,
  concentrationPct: null,
  concentrationLabel: null,
  reconcilable: false,
};

interface StoredAccountState {
  runId?: number | null;
  view?: AccountView;
  compareId?: number | null;
  filters?: DetailFilters;
}

function parseView(raw: string | null | undefined): AccountView {
  return raw === "diagnosis" || raw === "details" || raw === "experiments"
    ? raw
    : "overview";
}

function parsePositiveInt(raw: string | null): number | null {
  if (!raw || !/^\d+$/.test(raw)) return null;
  const value = Number(raw);
  return Number.isSafeInteger(value) && value > 0 ? value : null;
}

function parseBenchmarkSource(params: URLSearchParams): "local" | "tdx" {
  return params.get("benchmark_source") === "local" ? "local" : "tdx";
}

interface TdxBenchmarkCache {
  runId: number;
  dataVersion: string | null;
  benchmark: BenchmarkAnalysis;
}

function readStoredState(): StoredAccountState | null {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    return JSON.parse(raw) as StoredAccountState;
  } catch {
    return null;
  }
}

function writeStoredState(state: StoredAccountState) {
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {
    // 忽略隐私模式写入失败，不影响本次页面。
  }
}

function parseDetailFilters(params: URLSearchParams): DetailFilters {
  return {
    dateFrom: params.get("date_from") || "",
    dateTo: params.get("date_to") || "",
    code: params.get("code") || "",
    side: params.get("side") || "",
    reason: params.get("reason") || "",
    buyReason: params.get("buy_reason") || "",
    sellReason: params.get("sell_reason") || "",
    origin: params.get("filter_origin") || "",
  };
}

function applyFiltersToParams(params: URLSearchParams, filters: DetailFilters) {
  const mapping: Array<[string, string]> = [
    ["date_from", filters.dateFrom],
    ["date_to", filters.dateTo],
    ["code", filters.code],
    ["side", filters.side],
    ["reason", filters.reason],
    ["buy_reason", filters.buyReason],
    ["sell_reason", filters.sellReason],
    ["filter_origin", filters.origin],
  ];
  for (const [key, value] of mapping) {
    if (value) params.set(key, value);
    else params.delete(key);
  }
}

function buildAccountUrl(
  baseSearch: string,
  updates: Record<string, string | null>
): string {
  const params = new URLSearchParams(baseSearch);
  for (const [key, value] of Object.entries(updates)) {
    if (value == null || value === "") params.delete(key);
    else params.set(key, value);
  }
  const query = params.toString();
  return `/account${query ? `?${query}` : ""}`;
}

function clearDetail(
  setSnapshots: (value: AccountSnapshot[]) => void,
  setTrades: (value: AccountTrade[]) => void,
  setPositions: (value: AccountPosition[]) => void,
  setPositionStats: (value: AccountPositionStats | null) => void,
  setEvents: (value: AccountTimelineEvent[]) => void,
  setSummary: (value: AccountSummary | null) => void
) {
  setSnapshots([]);
  setTrades([]);
  setPositions([]);
  setPositionStats(null);
  setEvents([]);
  setSummary(null);
}

function formatParams(params: Record<string, unknown>): string {
  const entries = Object.entries(params || {});
  if (!entries.length) return "未提供";
  return entries
    .map(([key, value]) => {
      const text =
        value == null
          ? "—"
          : typeof value === "boolean"
            ? value
              ? "是"
              : "否"
            : typeof value === "object"
              ? JSON.stringify(value)
              : String(value);
      return `${key}=${text}`;
    })
    .join(" · ");
}

function RunMetaBar({
  run,
  summary,
  snapshotCount,
  closedCount,
  loading = false,
}: {
  run: AccountRun;
  summary: AccountSummary | null;
  snapshotCount: number | null;
  closedCount: number | null;
  loading?: boolean;
}) {
  const [paramsOpen, setParamsOpen] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const dataQualityRaw =
    summary?.data_quality ??
    (run.run_meta?.data_quality != null ? String(run.run_meta.data_quality) : "");
  const dataQuality = fmtDataQuality(dataQualityRaw);
  const runType = run.base_run_id ? `增量续算 · 基准 #${run.base_run_id}` : "全量回测";
  const strategyRef = run.run_meta?.strategy_ref;
  return (
    <div className="panel run-meta-bar mb-2">
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1 sm:hidden">
        <div className="min-w-0 truncate text-caption text-ink-2">
          <span className="num text-ink">
            {run.date_from.slice(5)} ~ {run.date_to.slice(5)}
          </span>
          <span> · {dataQuality}</span>
        </div>
        <button
          type="button"
          className="btn btn-subtle btn-sm"
          aria-expanded={mobileOpen}
          onClick={() => setMobileOpen((prev) => !prev)}
        >
          {mobileOpen ? "收起元数据" : "批次元数据"}
        </button>
      </div>
      <div
        className={`panel-body grid grid-cols-2 gap-x-4 gap-y-1.5 py-2 sm:flex sm:flex-wrap sm:items-center sm:gap-x-4 ${
          mobileOpen ? "flex" : "hidden sm:flex"
        }`}
      >
        <div className="min-w-0">
          <span className="text-caption text-ink-3">策略 </span>
          <span
            className="break-words text-caption font-semibold text-ink sm:text-body"
            title={run.strategy_name}
          >
            {fmtStrategyName(run.strategy_name)}
          </span>
        </div>
        <div className="min-w-0">
          <span className="text-caption text-ink-3">区间 </span>
          <span className="num text-caption text-ink sm:text-body">
            {run.date_from} ~ {run.date_to}
          </span>
        </div>
        <div className="min-w-0">
          <span className="text-caption text-ink-3">快照 </span>
          <span className="num text-caption text-ink sm:text-body">
            {loading ? (
              <Skeleton className="skeleton-inline" />
            ) : (
              `${snapshotCount ?? "—"} 天`
            )}
          </span>
        </div>
        <div className="min-w-0">
          <span className="text-caption text-ink-3">已平仓 </span>
          <span className="num text-caption text-ink sm:text-body">
            {loading ? <Skeleton className="skeleton-inline" /> : closedCount ?? "—"}
          </span>
        </div>
        <div className="min-w-0">
          <span className="text-caption text-ink-3">行情质量 </span>
          <span
            className="text-caption text-ink sm:text-body"
            title={dataQualityRaw || undefined}
          >
            {dataQuality}
          </span>
        </div>
        <div className="min-w-0">
          <span className="text-caption text-ink-3">类型 </span>
          <span className="text-caption text-ink sm:text-body">{runType}</span>
        </div>
        <div className="col-span-2 flex flex-wrap items-center gap-2 sm:ml-auto sm:col-span-1">
          <button
            type="button"
            className="btn btn-subtle btn-sm"
            aria-expanded={paramsOpen}
            onClick={() => setParamsOpen((prev) => !prev)}
          >
            {paramsOpen ? "收起冻结参数" : "冻结参数与数据来源"}
          </button>
          <Link
            to={`/strategies?strategy=${encodeURIComponent(run.strategy_name)}`}
            className="btn btn-ghost btn-sm"
          >
            操盘策略配置
          </Link>
        </div>
      </div>
      {paramsOpen ? (
        <div className="border-t border-hairline px-4 py-2.5 sm:px-[18px]">
          <div className="grid gap-1.5 text-caption text-ink-2">
            <div className="break-words">
              策略参数：<span className="font-mono">{formatParams(run.strategy_params || {})}</span>
            </div>
            <div className="break-words">
              冻结版本/引用：
              <span className="font-mono">
                {strategyRef ? JSON.stringify(strategyRef) : "历史版本未提供"}
              </span>
            </div>
            <div className="break-words">
              运行元数据：
              <span className="font-mono">{formatParams(run.run_meta || {})}</span>
            </div>
            <div>
              这里是该历史批次的冻结数据与旧版本记录；当前操盘策略配置请进入「操盘策略配置」查看，浏览不会修改已保存选择。
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
}

function formatFilterOrigin(origin: string): string {
  if (origin === "drawdown") return "最大回撤区间";
  return origin;
}

function DetailFiltersView({
  filters,
  onApply,
  onClear,
  onBackToChart,
  children,
  matched,
  totals,
}: {
  filters: DetailFilters;
  onApply: (next: DetailFilters) => void;
  onClear: () => void;
  onBackToChart: () => void;
  children: ReactNode;
  matched: { trades: number; positions: number; events: number | null };
  totals: { trades: number; positions: number; events: number | null };
}) {
  const [draft, setDraft] = useState<DetailFilters>(filters);
  useEffect(() => {
    setDraft(filters);
  }, [filters]);
  const hasFilter = Object.entries(filters).some(
    ([key, value]) => key !== "origin" && Boolean(value)
  );
  return (
    <div className="grid gap-3">
      <section className="panel" aria-label="交易明细筛选">
        <header className="panel-head flex-wrap">
          <div className="min-w-0">
            <h2 className="panel-title">交易明细 · 日期与股票筛选</h2>
            <p className="panel-desc">
              交割、持仓批次与决策时间线共用同一筛选；下方为局部筛选，全期指标与金额标签保持不变。
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {filters.origin ? (
              <Badge tone="brand">筛选来源：{formatFilterOrigin(filters.origin)}</Badge>
            ) : hasFilter ? (
              <Badge tone="outline">手动筛选</Badge>
            ) : (
              <Badge tone="muted">全期明细</Badge>
            )}
            <button type="button" className="btn btn-subtle btn-sm" onClick={onBackToChart}>
              返回表现概览图表
            </button>
          </div>
        </header>
        <div className="panel-body grid gap-3">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-4">
            <label className="field">
              <span className="field-label">起始日期</span>
              <input
                className="input"
                type="date"
                value={draft.dateFrom}
                onChange={(event) =>
                  setDraft((prev) => ({ ...prev, dateFrom: event.currentTarget.value }))
                }
              />
            </label>
            <label className="field">
              <span className="field-label">结束日期</span>
              <input
                className="input"
                type="date"
                value={draft.dateTo}
                onChange={(event) =>
                  setDraft((prev) => ({ ...prev, dateTo: event.currentTarget.value }))
                }
              />
            </label>
            <label className="field">
              <span className="field-label">股票代码</span>
              <input
                className="input"
                value={draft.code}
                placeholder="如 600001"
                onChange={(event) =>
                  setDraft((prev) => ({ ...prev, code: event.currentTarget.value.trim() }))
                }
              />
            </label>
            <label className="field">
              <span className="field-label">交割方向</span>
              <select
                className="select"
                value={draft.side}
                onChange={(event) =>
                  setDraft((prev) => ({ ...prev, side: event.currentTarget.value }))
                }
              >
                <option value="">全部</option>
                <option value="BUY">买入</option>
                <option value="SELL">卖出</option>
              </select>
            </label>
            <label className="field">
              <span className="field-label">原因/逻辑码</span>
              <input
                className="input"
                value={draft.reason}
                onChange={(event) =>
                  setDraft((prev) => ({ ...prev, reason: event.currentTarget.value.trim() }))
                }
              />
            </label>
            <label className="field">
              <span className="field-label">买点</span>
              <input
                className="input"
                value={draft.buyReason}
                onChange={(event) =>
                  setDraft((prev) => ({ ...prev, buyReason: event.currentTarget.value.trim() }))
                }
              />
            </label>
            <label className="field">
              <span className="field-label">卖点</span>
              <input
                className="input"
                value={draft.sellReason}
                onChange={(event) =>
                  setDraft((prev) => ({ ...prev, sellReason: event.currentTarget.value.trim() }))
                }
              />
            </label>
            <div className="flex flex-wrap items-end gap-2">
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => onApply({ ...draft, origin: filters.origin })}
              >
                应用筛选
              </button>
              <button type="button" className="btn btn-ghost" onClick={onClear}>
                清除筛选
              </button>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-caption text-ink-2">
            <span>
              匹配结果：交割 <span className="num text-ink">{matched.trades}</span> / {totals.trades}
            </span>
            <span>
              持仓批次 <span className="num text-ink">{matched.positions}</span> / {totals.positions}
            </span>
            <span>
              决策时间线 <span className="num text-ink">{matched.events ?? "—"}</span> / {totals.events ?? "—"}
            </span>
          </div>
          {filters.origin === "drawdown" ? (
            <p className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2 text-caption text-warning">
              高点到谷底为同期区间记录；未平仓盯市也会影响回撤，不能把卖出金额直接当作区间损失。
            </p>
          ) : null}
        </div>
      </section>
      {children}
    </div>
  );
}

export function AccountPage() {
  const search = useSearchParams();
  const searchString = search.toString();
  const requestedRunRaw = search.get("run_id");
  const requestedRunId = parsePositiveInt(requestedRunRaw);
  const hasRunParam = search.has("run_id");
  const activeView = parseView(search.get("view"));
  const compareRaw = search.get("compare");
  const compareId = compareRaw ? parsePositiveInt(compareRaw) ?? -1 : null;
  const detailFilters = useMemo(
    () => parseDetailFilters(new URLSearchParams(searchString)),
    [searchString]
  );

  const [runs, setRuns] = useState<AccountRun[]>([]);
  const [runsLoaded, setRunsLoaded] = useState(false);
  const [lookupTriedRunId, setLookupTriedRunId] = useState<number | null>(null);
  const [snapshots, setSnapshots] = useState<AccountSnapshot[]>([]);
  const [trades, setTrades] = useState<AccountTrade[]>([]);
  const [positions, setPositions] = useState<AccountPosition[]>([]);
  const [positionStats, setPositionStats] = useState<AccountPositionStats | null>(null);
  const [events, setEvents] = useState<AccountTimelineEvent[]>([]);
  const [summary, setSummary] = useState<AccountSummary | null>(null);
  const [analysis, setAnalysis] = useState<AccountAnalysisData | null>(null);
  const analysisRef = useRef<AccountAnalysisData | null>(null);
  const analysisLoadingRef = useRef(false);
  const initialBenchmarkSource = parseBenchmarkSource(search);
  const [benchmarkSource, setBenchmarkSource] = useState<"local" | "tdx">(
    initialBenchmarkSource
  );
  const benchmarkSourceRef = useRef<"local" | "tdx">(
    initialBenchmarkSource
  );
  const [tdxBenchmark, setTdxBenchmark] = useState<TdxBenchmarkCache | null>(
    null
  );
  const benchmarkSeq = useRef(0);
  const [benchmarkLoading, setBenchmarkLoading] = useState(false);
  const [benchmarkError, setBenchmarkError] = useState<string | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [auxLoading, setAuxLoading] = useState(false);
  const [eventsError, setEventsError] = useState<string | null>(null);
  const auxError = [eventsError, benchmarkError].filter(Boolean).join("；");
  const [partialError, setPartialError] = useState<string | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<AccountRun | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [incrementing, setIncrementing] = useState(false);
  const [incrementConfirm, setIncrementConfirm] = useState(false);
  const [actionsOpen, setActionsOpen] = useState(false);
  // 增量是原地追加：runId 不变，必须显式触发详情重取（否则图表/表格保持旧数据）。
  const [detailRefresh, setDetailRefresh] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  // 响应必须绑定发起时的 runId：切换 run 后旧响应不得覆盖新数据（D3）。
  const requestSeq = useRef(0);
  const loadedRunIdRef = useRef<number | null>(null);
  const [detailRunId, setDetailRunId] = useState<number | null>(null);
  const actionMenuRef = useRef<HTMLDivElement>(null);

  const runId =
    runsLoaded && requestedRunId != null && runs.some((run) => run.id === requestedRunId)
      ? requestedRunId
      : null;
  const staleRunId =
    runsLoaded && hasRunParam && runId == null
      ? requestedRunId ?? requestedRunRaw
      : null;

  const selectedRun = useMemo(
    () => runs.find((run) => run.id === runId) ?? null,
    [runs, runId]
  );
  const detailMatchesRun = runId != null && detailRunId === runId;
  const eventsPending = auxLoading && events.length === 0;
  const activeSummary = detailMatchesRun ? summary : null;
  const latest = detailMatchesRun
    ? snapshots[snapshots.length - 1] ?? null
    : null;
  const maxDrawdown =
    activeSummary?.max_drawdown ?? selectedRun?.max_drawdown ?? null;
  const totalReturn =
    activeSummary?.total_return ?? selectedRun?.total_return ?? null;

  const loadRuns = useCallback(async (_preferred: number | null = null) => {
    const resp = await fetchAllAccountRuns();
    const data = resp.data || [];
    setRuns(data);
    setRunsLoaded(true);
    setError(null);
    return data;
  }, []);

  useEffect(() => {
    let active = true;
    loadRuns().catch((exc) => {
      if (!active) return;
      setRuns([]);
      setRunsLoaded(true);
      setError(exc instanceof Error ? exc.message : String(exc));
    });
    return () => {
      active = false;
    };
  }, [loadRuns]);

  // 历史批次超过列表 limit 或列表刚截断时，用直接摘要查询核验深链 ID：
  // 只有服务端确实无该批次才判失效，不把“不在前 20 条”误判成已删除。
  useEffect(() => {
    if (!runsLoaded || !hasRunParam || requestedRunId == null) return;
    if (runs.some((run) => run.id === requestedRunId)) {
      if (lookupTriedRunId !== requestedRunId) setLookupTriedRunId(requestedRunId);
      return;
    }
    if (lookupTriedRunId === requestedRunId) return;
    setLookupTriedRunId(requestedRunId);
    let active = true;
    fetchAccountSummary(requestedRunId)
      .then((resp) => {
        if (!active) return;
        const run = resp.run;
        if (run && run.id === requestedRunId) {
          setRuns((prev) =>
            prev.some((item) => item.id === run.id) ? prev : [run, ...prev]
          );
        }
      })
      .catch(() => {
        // 404/网络错误：保持失效提示，不静默切到其他批次。
      });
    return () => {
      active = false;
    };
  }, [runsLoaded, hasRunParam, requestedRunId, runs, lookupTriedRunId]);

  // URL 默认批次 / 会话恢复：显式失效 run_id 不自动切到其他批次。
  useEffect(() => {
    if (!runsLoaded) return;
    if (hasRunParam) return;
    if (!runs.length) return;
    const stored = readStoredState();
    const params = new URLSearchParams(searchString);
    const bare = Array.from(params.keys()).length === 0;
    const storedRunId =
      stored?.runId != null && runs.some((run) => run.id === stored.runId)
        ? stored.runId
        : null;
    const targetRun = storedRunId ?? runs[0].id;
    params.set("run_id", String(targetRun));
    if (!params.has("view")) {
      params.set("view", bare && stored?.view ? stored.view : "overview");
    }
    if (bare && stored) {
      if (
        stored.compareId != null &&
        stored.compareId !== targetRun &&
        runs.some((run) => run.id === stored.compareId)
      ) {
        params.set("compare", String(stored.compareId));
      }
      if (stored.filters) applyFiltersToParams(params, stored.filters);
    }
    navigate(buildAccountUrl("", Object.fromEntries(params.entries())), { replace: true });
  }, [runsLoaded, runs, hasRunParam, searchString]);

  // 会话记忆：各中心切换时保留最近一次批次/视图/筛选（显式 query 优先）。
  useEffect(() => {
    if (!runsLoaded) return;
    writeStoredState({
      runId: runId ?? (staleRunId ? null : runs[0]?.id ?? null),
      view: activeView,
      compareId,
      filters: detailFilters,
    });
  }, [runsLoaded, runId, staleRunId, runs, activeView, compareId, detailFilters]);

  useEffect(() => {
    if (!actionsOpen) return;
    const onPointerDown = (event: MouseEvent) => {
      if (!actionMenuRef.current?.contains(event.target as Node)) setActionsOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setActionsOpen(false);
    };
    window.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [actionsOpen]);

  // URL（含浏览器前进/后退）是基准来源唯一真源：无参数默认 TDX，显式 local 离线。
  useEffect(() => {
    const next = parseBenchmarkSource(new URLSearchParams(searchString));
    if (benchmarkSourceRef.current !== next) {
      benchmarkSourceRef.current = next;
      setBenchmarkSource(next);
      if (next === "local") {
        benchmarkSeq.current += 1;
        setBenchmarkLoading(false);
        setBenchmarkError(null);
      } else {
        setBenchmarkError(null);
      }
    }
  }, [searchString]);

  useEffect(() => {
    const requestId = ++requestSeq.current;
    const sameRunRefresh = loadedRunIdRef.current === runId && runId != null;
    setDetailError(null);
    setEventsError(null);
    setPartialError(null);
    if (!sameRunRefresh) {
      setBenchmarkError(null);
      loadedRunIdRef.current = null;
      setDetailRunId(null);
      // 切换 run 立即清空旧详情并进入明确加载态，绝不混用新旧批次。
      clearDetail(
        setSnapshots,
        setTrades,
        setPositions,
        setPositionStats,
        setEvents,
        setSummary
      );
      analysisRef.current = null;
      setAnalysis(null);
      setTdxBenchmark(null);
      benchmarkSeq.current += 1;
      setBenchmarkLoading(false);
    }
    if (!runId) {
      setDetailLoading(false);
      setAuxLoading(false);
      setBenchmarkLoading(false);
      analysisLoadingRef.current = false;
      return;
    }
    setDetailLoading(true);
    setAuxLoading(true);
    analysisLoadingRef.current = true;
    const isCurrent = () => requestSeq.current === requestId;
    // 主事务固定 local：核心数据先呈现，不被慢/失败 TDX 阻塞；
    // 决策时间线独立请求，两者任一失败都不清空另一侧已成功内容。
    fetchAccountAnalysis(runId, {
      benchmarkSource: "local",
      includeRaw: true,
    })
      .then((envelope) => {
        if (!isCurrent()) return;
        analysisLoadingRef.current = false;
        const data = envelope.data;
        const previousVersion = analysisRef.current?.data_version ?? null;
        analysisRef.current = data;
        setAnalysis(data);
        setTdxBenchmark(null);
        benchmarkSeq.current += 1;
        setBenchmarkLoading(false);
        if ((data.data_version ?? null) !== previousVersion) {
          setBenchmarkError(null);
        }
        setSnapshots(data.snapshots || []);
        setTrades(data.trades || []);
        setPositions(data.positions || []);
        setPositionStats(data.positionStats || null);
        setSummary(data.summary || null);
        const warnings = data.warnings || [];
        if (warnings.length) {
          setPartialError(`部分数据已降级：${warnings.join("；")}`);
        }
        loadedRunIdRef.current = runId;
        setDetailRunId(runId);
        setDetailLoading(false);
      })
      .catch((exc: unknown) => {
        if (!isCurrent()) return;
        analysisLoadingRef.current = false;
        if (!sameRunRefresh) {
          clearDetail(
            setSnapshots,
            setTrades,
            setPositions,
            setPositionStats,
            setEvents,
            setSummary
          );
          analysisRef.current = null;
          setAnalysis(null);
          setTdxBenchmark(null);
        }
        setDetailError(
          `批次详情读取失败：批次分析（${
            exc instanceof Error ? exc.message : String(exc)
          }）`
        );
        setDetailLoading(false);
      });
    fetchAccountEvents(runId)
      .then((eventResult) => {
        if (!isCurrent()) return;
        setEvents(eventResult.data || []);
        setEventsError(null);
      })
      .catch((exc: unknown) => {
        if (!isCurrent()) return;
        if (!sameRunRefresh) setEvents([]);
        setEventsError(
          `辅助数据暂不可用：决策时间线（${
            exc instanceof Error ? exc.message : String(exc)
          }）`
        );
      })
      .finally(() => {
        if (isCurrent()) setAuxLoading(false);
      });
  }, [runId, detailRefresh]);

  // TDX 仅作补充：本地主事务已呈现后，再用 compact（include_raw=false）取基准；
  // 仅在 data_version 与当前主分析完全一致且 run/来源仍为当前时才合并基准字段。
  useEffect(() => {
    if (analysisLoadingRef.current) return;
    if (
      !runId ||
      !analysis ||
      analysis.run_id !== runId ||
      analysis.available !== true
    ) {
      if (benchmarkSourceRef.current !== "tdx") {
        benchmarkSeq.current += 1;
        setBenchmarkLoading(false);
      }
      return;
    }
    if (benchmarkSource !== "tdx") {
      benchmarkSeq.current += 1;
      setBenchmarkLoading(false);
      setBenchmarkError(null);
      return;
    }
    const dataVersion = analysis.data_version ?? null;
    if (
      tdxBenchmark &&
      tdxBenchmark.runId === runId &&
      tdxBenchmark.dataVersion === dataVersion
    ) {
      setBenchmarkLoading(false);
      return;
    }
    const requestId = ++benchmarkSeq.current;
    setBenchmarkLoading(true);
    fetchAccountAnalysis(runId, {
      benchmarkSource: "tdx",
      includeRaw: false,
    })
      .then((envelope) => {
        if (benchmarkSeq.current !== requestId) return;
        if (benchmarkSourceRef.current !== "tdx") return;
        if (loadedRunIdRef.current !== runId) return;
        const current = analysisRef.current;
        if (
          !current ||
          current.run_id !== runId ||
          current.analysis_version !== envelope.data.analysis_version ||
          (current.data_version ?? null) !== dataVersion ||
          (envelope.data.data_version ?? null) !== dataVersion
        ) {
          setBenchmarkLoading(false);
          setBenchmarkError(
            "辅助数据暂不可用：基准数据版本已变化，未合并旧快照（已保留当前主分析）"
          );
          return;
        }
        const bench = envelope.data.benchmark;
        if (!bench) {
          setBenchmarkLoading(false);
          setBenchmarkError("辅助数据暂不可用：基准数据缺失");
          return;
        }
        setTdxBenchmark({ runId, dataVersion, benchmark: bench });
        if (!bench.available && bench.reason === "provider_error") {
          setBenchmarkError(
            `辅助数据暂不可用：基准数据（${
              bench.detail ?? "TDX 读取失败"
            }）`
          );
        } else {
          setBenchmarkError(null);
        }
      })
      .catch((exc: unknown) => {
        if (benchmarkSeq.current !== requestId) return;
        if (benchmarkSourceRef.current !== "tdx") return;
        if (loadedRunIdRef.current !== runId) return;
        setBenchmarkError(
          `辅助数据暂不可用：基准数据（${
            exc instanceof Error ? exc.message : String(exc)
          }）`
        );
      })
      .finally(() => {
        if (benchmarkSeq.current === requestId) setBenchmarkLoading(false);
      });
  }, [runId, analysis, benchmarkSource, tdxBenchmark, detailRefresh]);

  const selectRun = useCallback(
    (id: number) => {
      setActionError(null);
      const current = new URLSearchParams(searchString);
      const next = new URLSearchParams();
      next.set("run_id", String(id));
      next.set("view", activeView);
      for (const [key, value] of current.entries()) {
        if (key === "from" || key.startsWith("sel_")) next.set(key, value);
      }
      const sourceParam = current.get("benchmark_source");
      if (sourceParam) next.set("benchmark_source", sourceParam);
      navigate(`/account?${next.toString()}`);
    },
    [activeView, searchString]
  );

  const setView = useCallback(
    (view: AccountView) => {
      navigate(buildAccountUrl(searchString, { view }), { replace: false });
    },
    [searchString]
  );

  const updateCompare = useCallback(
    (id: number | null) => {
      navigate(
        buildAccountUrl(searchString, { compare: id == null ? null : String(id) }),
        { replace: false }
      );
    },
    [searchString]
  );

  const runIncremental = useCallback(async () => {
    setIncrementConfirm(false);
    if (!runId || incrementing) return;
    setIncrementing(true);
    setActionError(null);
    try {
      const resp = await createIncrementalAccountRun(runId);
      try {
        await loadRuns(resp.data.id);
      } catch {
        // 追加成功但列表刷新失败：至少让用户看到并选中原记录。
        setRuns([resp.data]);
      }
      if (resp.data.id !== runId) {
        navigate(
          buildAccountUrl(searchString, {
            run_id: String(resp.data.id),
            view: activeView,
          }),
          { replace: true }
        );
      }
      // 同一 runId 不会触发详情 effect，显式刷新快照/交割单/统计。
      setDetailRefresh((n) => n + 1);
    } catch (exc) {
      setActionError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setIncrementing(false);
    }
  }, [runId, incrementing, loadRuns, searchString, activeView]);

  const confirmDelete = useCallback(async () => {
    if (!deleteTarget) return;
    const deletingId = deleteTarget.id;
    setDeleting(true);
    try {
      await deleteAccountRun(deletingId);
      setDeleteTarget(null);
      let data: AccountRun[] = [];
      try {
        data = await loadRuns();
      } catch {
        setRuns((prev) => prev.filter((run) => run.id !== deletingId));
      }
      const params = new URLSearchParams(searchString);
      if (params.get("run_id") === String(deletingId)) {
        if (data.length) params.set("run_id", String(data[0].id));
        else params.delete("run_id");
      }
      if (params.get("compare") === String(deletingId)) params.delete("compare");
      navigate(`/account?${params.toString()}`, { replace: true });
    } catch (exc) {
      setActionError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setDeleting(false);
    }
  }, [deleteTarget, loadRuns, searchString]);

  const analysisUnavailable =
    detailMatchesRun && analysis != null && analysis.available === false;
  const analysisUnavailableReason =
    analysis?.empty_reason || "analysis_unavailable";
  const monthly = analysis?.monthlyReturns ?? [];
  const drawdownEpisode = analysis?.drawdownEpisode ?? EMPTY_DRAWDOWN_EPISODE;
  const tdxCacheMatches =
    benchmarkSource === "tdx" &&
    tdxBenchmark != null &&
    analysis != null &&
    tdxBenchmark.runId === analysis.run_id &&
    (analysis.data_version ?? null) === tdxBenchmark.dataVersion;
  const tdxFailureBenchmark = useMemo<BenchmarkAnalysis | null>(() => {
    if (benchmarkSource !== "tdx" || !benchmarkError || !analysis) return null;
    return {
      source: "tdx",
      code: analysis.benchmark?.code ?? "SH000001",
      name: analysis.benchmark?.name ?? "上证指数",
      available: false,
      reason: "provider_error",
      detail: benchmarkError,
      coverage: analysis.benchmark?.coverage ?? {},
      points: [],
      comparison: {
        ...EMPTY_BENCHMARK_COMPARISON,
        disclosure: benchmarkError,
      },
      same_start: {
        ...EMPTY_SAME_START,
        disclosure: benchmarkError,
      },
      same_start_display: [],
    };
  }, [analysis, benchmarkError, benchmarkSource]);
  const activeBenchmark: BenchmarkAnalysis | null =
    tdxCacheMatches && tdxBenchmark
      ? tdxBenchmark.benchmark
      : benchmarkSource === "tdx" && tdxFailureBenchmark
        ? tdxFailureBenchmark
        : analysis?.benchmark ?? null;
  const benchmarkComparison =
    activeBenchmark?.comparison ?? EMPTY_BENCHMARK_COMPARISON;
  const sameStartBenchmark =
    activeBenchmark?.same_start ?? EMPTY_SAME_START;
  const sameStartDisplay = activeBenchmark?.same_start_display ?? [];
  const contributionHighlights =
    analysis?.contribution?.highlights ?? EMPTY_HIGHLIGHTS;
  const groupsByDimension =
    analysis?.groups ?? { buy: [], sell: [], hold: [], stock: [] };
  const groupDrilldowns = analysis?.groupDrilldowns ?? {};
  const topNegativeBuyGroup =
    analysis?.diagnosis?.topNegativeBuyGroup ?? null;
  const sharpe = activeSummary ? activeSummary.sharpe : null;
  const benchmarkPending =
    benchmarkSource === "tdx" &&
    (benchmarkLoading ||
      (detailMatchesRun &&
        analysis != null &&
        analysis.available === true &&
        !tdxCacheMatches &&
        !benchmarkError));
  const refetchBenchmarkSource = useCallback(
    (next: "local" | "tdx") => {
      if (next === benchmarkSourceRef.current) return;
      benchmarkSourceRef.current = next;
      setBenchmarkSource(next);
      if (next === "local") {
        benchmarkSeq.current += 1;
        setBenchmarkLoading(false);
        setBenchmarkError(null);
      } else {
        setBenchmarkError(null);
      }
      navigate(
        buildAccountUrl(searchString, {
          benchmark_source: next === "local" ? "local" : null,
        }),
        { replace: false }
      );
    },
    [searchString]
  );

  const filteredTrades = useMemo(
    () =>
      filterTrades(detailMatchesRun ? trades : [], {
        dateFrom: detailFilters.dateFrom || undefined,
        dateTo: detailFilters.dateTo || undefined,
        code: detailFilters.code || undefined,
        side: detailFilters.side || undefined,
        reason: detailFilters.reason || undefined,
      }),
    [detailMatchesRun, trades, detailFilters]
  );
  const filteredPositions = useMemo(
    () =>
      filterPositions(detailMatchesRun ? positions : [], {
        dateFrom: detailFilters.dateFrom || undefined,
        dateTo: detailFilters.dateTo || undefined,
        code: detailFilters.code || undefined,
        reason: detailFilters.reason || undefined,
        buyReason: detailFilters.buyReason || undefined,
        sellReason: detailFilters.sellReason || undefined,
      }),
    [detailMatchesRun, positions, detailFilters]
  );
  const filteredEvents = useMemo(
    () =>
      filterEvents(detailMatchesRun ? events : [], {
        dateFrom: detailFilters.dateFrom || undefined,
        dateTo: detailFilters.dateTo || undefined,
        code: detailFilters.code || undefined,
      }),
    [detailMatchesRun, events, detailFilters]
  );

  const applyDetailFilters = useCallback(
    (next: DetailFilters, origin?: string) => {
      const params = new URLSearchParams(searchString);
      applyFiltersToParams(params, { ...next, origin: origin ?? next.origin });
      params.set("view", "details");
      navigate(`/account?${params.toString()}`, { replace: false });
    },
    [searchString]
  );

  const clearDetailFilters = useCallback(() => {
    const params = new URLSearchParams(searchString);
    applyFiltersToParams(params, EMPTY_FILTERS);
    navigate(`/account?${params.toString()}`, { replace: true });
  }, [searchString]);

  const openDetailsForRange = useCallback(
    (dateFrom: string, dateTo: string, origin: string) => {
      const params = new URLSearchParams(searchString);
      applyFiltersToParams(params, {
        ...EMPTY_FILTERS,
        dateFrom,
        dateTo,
        origin,
      });
      params.set("view", "details");
      navigate(`/account?${params.toString()}`, { replace: false });
    },
    [searchString]
  );

  const backToOverviewChart = useCallback(() => {
    const params = new URLSearchParams(searchString);
    applyFiltersToParams(params, EMPTY_FILTERS);
    params.set("view", "overview");
    navigate(`/account?${params.toString()}`, { replace: false });
  }, [searchString]);

  const selectedIsUser = selectedRun ? isUserStrategyRun(selectedRun) : false;
  const fromSelection = search.get("from") === "selection";
  const selFrom = search.get("sel_from");
  const selTo = search.get("sel_to");
  const returnSelectionHref = (() => {
    if (!selFrom || !selTo) return "/";
    const params = new URLSearchParams({
      date_from: selFrom,
      date_to: selTo,
      from: "account",
    });
    if (runId != null) params.set("run_id", String(runId));
    const carry: Array<[string, string]> = [
      ["sel_caliber", "caliber"],
      ["sel_horizon", "horizon"],
      ["sel_trend", "trend"],
      ["sel_period", "period"],
    ];
    for (const [fromKey, toKey] of carry) {
      const value = search.get(fromKey);
      if (value) params.set(toKey, value);
    }
    return `/?${params.toString()}`;
  })();
  // 跨中心同期：携带操盘页的安全视图/筛选/对比参数为 back_*，供选股页原样返回。
  const syncParams = new URLSearchParams({
    date_from: selectedRun?.date_from ?? "",
    date_to: selectedRun?.date_to ?? "",
    from: "account",
  });
  if (selectedRun) syncParams.set("run_id", String(selectedRun.id));
  for (const key of [
    "view",
    "compare",
    "date_from",
    "date_to",
    "code",
    "side",
    "reason",
    "buy_reason",
    "sell_reason",
    "filter_origin",
  ]) {
    const value = search.get(key);
    if (value) syncParams.set(`back_${key}`, value);
  }
  const selectionSyncHref = `/?${syncParams.toString()}`;

  return (
    <>
      <PageHeader
        eyebrow="ACCOUNT · 操盘策略"
        title={selectedRun ? selectedRun.display_name || selectedRun.strategy_name : "操盘策略"}
        actions={
          <>
            {runs.length > 0 ? (
              <RunPicker
                runs={runs}
                runId={runId}
                onSelect={selectRun}
                onDelete={setDeleteTarget}
              />
            ) : !runsLoaded ? (
              <>
                <Skeleton
                  className="skeleton-button hidden sm:inline-block"
                  style={{ width: 220, height: 34 }}
                />
                <Skeleton
                  className="skeleton-button"
                  style={{ width: 150, height: 34 }}
                />
              </>
            ) : null}
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => setCreateOpen(true)}
            >
              <IconPlus size={15} />
              新建回测
            </button>
            {selectedRun ? (
              <button
                type="button"
                className="btn btn-ghost hidden sm:inline-flex"
                onClick={() => setView("experiments")}
              >
                对比
              </button>
            ) : null}
            {runId != null ? (
              <div className="relative" ref={actionMenuRef}>
                <button
                  type="button"
                  className="btn btn-ghost"
                  aria-haspopup="menu"
                  aria-expanded={actionsOpen}
                  onClick={() => setActionsOpen((prev) => !prev)}
                >
                  批次操作
                </button>
                {actionsOpen ? (
                  <div
                    role="menu"
                    aria-label="批次操作"
                    className="nav-menu right-0 left-auto w-[280px]"
                  >
                    <button
                      type="button"
                      role="menuitem"
                      className="btn btn-ghost group w-full justify-start"
                      onClick={() => {
                        setActionsOpen(false);
                        setIncrementConfirm(true);
                      }}
                      disabled={!runId || incrementing}
                    >
                      <IconRefresh size={15} />
                      {incrementing ? "增量回测中…" : "增量回测"}
                      <HintIcon as="span" label="增量回测说明" align="start">
                        {TOOLTIP}
                      </HintIcon>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="btn btn-danger w-full justify-start"
                      onClick={() => {
                        setActionsOpen(false);
                        if (selectedRun) setDeleteTarget(selectedRun);
                      }}
                    >
                      删除批次（需确认）
                    </button>
                  </div>
                ) : null}
              </div>
            ) : !runsLoaded ? (
              <Skeleton className="skeleton-button" style={{ width: 84, height: 34 }} />
            ) : null}
          </>
        }
      />

      {fromSelection ? (
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-normal-line bg-normal-soft px-3.5 py-2 text-caption text-normal-text">
          <span>
            来自选股策略的同期查询
            {selFrom && selTo ? (
              <span className="num ml-1">
                {selFrom} ~ {selTo}
              </span>
            ) : null}
            ；日期重叠不能证明某笔交易来自某次扫描，也不计算机会转化率或漏买损失。
          </span>
          <Link to={returnSelectionHref} className="btn btn-subtle btn-sm">
            返回选股策略
          </Link>
        </div>
      ) : null}

      {staleRunId != null ? (
        <div className="alert-danger mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg px-3.5 py-2.5 text-body">
          <span className="flex items-center gap-2">
            <IconAlert size={15} />
            链接中的回测批次 #{String(staleRunId)} 不存在或已删除；不会静默切换成其他批次或最新记录。
          </span>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => {
              if (!runs.length) return;
              navigate(
                buildAccountUrl("", {
                  run_id: String(runs[0].id),
                  view: activeView,
                }),
                { replace: false }
              );
            }}
          >
            明确切换到最新批次 #{runs[0]?.id ?? "—"}
          </button>
        </div>
      ) : null}

      {error ? (
        <div className="alert-danger mb-3 flex items-center gap-2 rounded-lg px-3.5 py-2.5 text-body">
          <IconAlert size={15} />
          回测列表加载失败：{error}（不会自动展示其他数据）
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => {
              loadRuns().catch(() => undefined);
            }}
          >
            重试
          </button>
        </div>
      ) : null}

      {actionError ? (
        <div className="alert-danger mb-3 flex items-center gap-2 rounded-lg px-3.5 py-2.5 text-body">
          <IconAlert size={15} />
          {actionError}
        </div>
      ) : null}

      {detailError ? (
        <div className="alert-danger mb-3 flex items-center gap-2 rounded-lg px-3.5 py-2.5 text-body">
          <IconAlert size={15} />
          {detailError}
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => setDetailRefresh((n) => n + 1)}
          >
            重试
          </button>
        </div>
      ) : null}

      {partialError ? (
        <div
          data-testid="partial-error"
          className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2.5 text-caption text-warning"
        >
          <span>{partialError}</span>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => setDetailRefresh((n) => n + 1)}
          >
            重试
          </button>
        </div>
      ) : null}

      {auxError ? (
        <div
          data-testid="aux-error"
          className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-hairline px-3.5 py-2.5 text-caption text-ink-2"
        >
          <span>{auxError}（核心结果仍可用）</span>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => setDetailRefresh((n) => n + 1)}
          >
            重试
          </button>
        </div>
      ) : null}

      <CreateRunModal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onCreated={(run) => {
          loadRuns(run.id)
            .then(() => {
              navigate(
                buildAccountUrl("", { run_id: String(run.id), view: "overview" }),
                { replace: false }
              );
            })
            .catch(() => {
              setRuns([run]);
              setRunsLoaded(true);
              navigate(
                buildAccountUrl("", { run_id: String(run.id), view: "overview" }),
                { replace: false }
              );
            });
        }}
      />

      <DeleteRunModal
        run={deleteTarget}
        loading={deleting}
        onClose={() => {
          if (!deleting) setDeleteTarget(null);
        }}
        onConfirm={confirmDelete}
      />

      <Modal
        open={incrementConfirm}
        onClose={() => setIncrementConfirm(false)}
        title="确认增量回测"
        description={`${TOOLTIP}。将追加当前批次之后的新增数据并重新计算；不改写已有区间与已落库汇总。`}
        footer={
          <>
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => setIncrementConfirm(false)}
              disabled={incrementing}
            >
              取消
            </button>
            <button
              type="button"
              className="btn btn-primary"
              onClick={runIncremental}
              disabled={!runId || incrementing}
            >
              确认增量回测
            </button>
          </>
        }
      >
        <p className="text-body text-ink-2">
          当前批次 {selectedRun ? `#${selectedRun.id}` : "—"}：
          <span className="num">{selectedRun?.date_from ?? "—"}</span> ~{" "}
          <span className="num">{selectedRun?.date_to ?? "—"}</span>
          {incrementing ? " · 正在执行…" : ""}
        </p>
      </Modal>

      {!runsLoaded ? (
        <AccountViewSkeleton view={activeView} includeChrome />
      ) : runs.length === 0 ? (
        error ? (
          <div className="panel p-0">
            <EmptyState
              title="回测列表加载失败"
              description="无法读取批次列表，不会展示伪空态或伪造批次；请重试。"
              action={
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => {
                    loadRuns().catch(() => undefined);
                  }}
                >
                  重试读取
                </button>
              }
            />
          </div>
        ) : (
          <EmptyRuns onCreate={() => setCreateOpen(true)} />
        )
      ) : staleRunId != null ? (
        <div className="panel p-0">
          <EmptyState
            title="当前链接批次不可用"
            description="请选择其他有效批次，或点击顶部按钮明确切换到最新批次；不会静默替换。"
            action={
              <div className="flex flex-wrap items-center justify-center gap-2">
                {runs[0] ? (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => selectRun(runs[0].id)}
                  >
                    选择最新批次 #{runs[0].id}
                  </button>
                ) : null}
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={() => setCreateOpen(true)}
                >
                  新建回测
                </button>
              </div>
            }
          />
        </div>
      ) : selectedRun ? (
        <div className="grid gap-3" aria-busy={detailLoading && detailMatchesRun}>
          {analysisUnavailable ? (
            <div className="panel p-0" data-testid="analysis-unavailable">
              <EmptyState
                title="批次分析不可用"
                description={`批次 #${selectedRun.id} 的分析结果不可用（原因：${analysisUnavailableReason}）；不会以 0 或普通空账户展示。`}
                action={
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => setDetailRefresh((n) => n + 1)}
                  >
                    重试分析
                  </button>
                }
              />
            </div>
          ) : (
            <>
          {detailLoading && detailMatchesRun ? (
            <span className="sr-only" role="status">
              正在更新批次详情…
            </span>
          ) : null}
          <RunMetaBar
            run={selectedRun}
            summary={activeSummary}
            snapshotCount={detailMatchesRun ? snapshots.length : null}
            closedCount={activeSummary?.closed_count ?? null}
            loading={!detailMatchesRun}
          />

          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-hairline pb-1.5">
            <div className="tabs" role="tablist" aria-label="操盘策略视图">
              {VIEW_TABS.map((tab) => (
                <button
                  key={tab.key}
                  type="button"
                  role="tab"
                  aria-selected={activeView === tab.key}
                  className="tab"
                  data-active={activeView === tab.key}
                  onClick={() => setView(tab.key)}
                >
                  {tab.label}
                </button>
              ))}
            </div>
            <div className="ml-auto flex shrink-0 items-center gap-2">
              <Link
                to={selectionSyncHref}
                className="btn btn-ghost btn-sm shrink-0"
                aria-label="查看同期扫描表现"
              >
                <span className="hidden sm:inline">查看同期扫描表现</span>
                <span className="sm:hidden">同期扫描</span>
              </Link>
              <span className="hidden text-caption text-ink-3 sm:inline">
                批次 #{selectedRun.id} · {selectedRun.source.toUpperCase()}
              </span>
            </div>
          </div>

          {!detailMatchesRun ? <AccountViewSkeleton view={activeView} /> : null}

          {activeView === "overview" && detailMatchesRun ? (
            <div className="grid gap-3">
              <div className="metric-strip account-metrics grid-cols-2 lg:grid-cols-4">
                <div
                  className="metric-cell"
                  tabIndex={0}
                  role="group"
                  aria-label={`累计收益 ${fmtPct(totalReturn)}，区间 ${selectedRun.date_from} 至 ${selectedRun.date_to}，按原批次起点计算`}
                >
                  <div className="metric-label">累计收益</div>
                  <div className={`metric-value ${pnlClass(totalReturn)}`}>
                    {fmtPct(totalReturn)}
                  </div>
                  <div className="metric-sub">
                    <span className="hidden sm:inline">
                      {selectedRun.date_from.slice(5)}~{selectedRun.date_to.slice(5)} ·{" "}
                    </span>
                    原批次起点
                  </div>
                </div>
                <button
                  type="button"
                  className="metric-cell metric-cell-button"
                  onClick={() => {
                    if (
                      drawdownEpisode.hasDrawdown &&
                      drawdownEpisode.peakDate &&
                      drawdownEpisode.troughDate
                    ) {
                      openDetailsForRange(
                        drawdownEpisode.peakDate,
                        drawdownEpisode.troughDate,
                        "drawdown"
                      );
                    } else {
                      setView("diagnosis");
                    }
                  }}
                  aria-label="最大回撤，点击直接定位最深区间原始明细"
                >
                  <div className="metric-label">最大回撤（点击定位）</div>
                  <div className={`metric-value ${pnlClass(maxDrawdown)}`}>
                    {fmtPct(maxDrawdown)}
                  </div>
                  <div className="metric-sub">
                    {!drawdownEpisode.hasData
                      ? "暂无快照"
                      : !drawdownEpisode.hasDrawdown
                        ? "本段无回撤"
                        : drawdownEpisode.peakDate
                          ? `前高 ${drawdownEpisode.peakDate.slice(5)} → 谷底 ${drawdownEpisode.troughDate?.slice(5) ?? "—"}`
                          : "前高日期未知（不猜测）"}
                  </div>
                </button>
                <div
                  className="metric-cell"
                  tabIndex={0}
                  role="group"
                  aria-label={`年化夏普 ${sharpe == null ? "不可算" : sharpe.toFixed(2)}，按相邻日权益收益、样本标准差、252 日年化、无风险利率 0`}
                >
                  <div className="metric-label">年化夏普</div>
                  <div className="metric-value num">
                    {sharpe == null ? "不可算" : sharpe.toFixed(2)}
                  </div>
                  <div className="metric-sub">
                    日频年化 · 不足不可算
                  </div>
                </div>
                <div
                  className="metric-cell"
                  tabIndex={0}
                  role="group"
                  aria-label={`相对上证收益差 ${benchmarkPending ? "正在读取基准" : benchmarkComparison.available ? fmtPoints(benchmarkComparison.diffPctPoints) : "不可用"}，按双方首末同日收盘收益率相减`}
                >
                  <div className="metric-label">相对上证收益差（百分点）</div>
                  <div
                    className={`metric-value ${pnlClass(benchmarkComparison.diffPctPoints)}`}
                  >
                    {benchmarkPending ? (
                      <Skeleton className="skeleton-inline" style={{ width: "58%", height: "1em" }} />
                    ) : benchmarkComparison.available &&
                    benchmarkComparison.diffPctPoints != null
                      ? `${benchmarkComparison.diffPctPoints > 0 ? "+" : ""}${benchmarkComparison.diffPctPoints.toFixed(2)}`
                      : "—"}
                  </div>
                  <div className="metric-sub">
                    {benchmarkPending ? "正在读取基准…" : benchmarkComparison.available &&
                    benchmarkComparison.firstDate &&
                    benchmarkComparison.lastDate
                      ? "首末同日收盘"
                      : benchmarkComparison.reason === "missing_first"
                        ? "缺首日指数收盘，不展示全段差额"
                        : benchmarkComparison.reason === "missing_last"
                          ? "缺末日指数收盘，不展示全段差额"
                          : "基准数据不足，不展示差额"}
                  </div>
                </div>
              </div>

              <div className="grid gap-3 lg:grid-cols-[minmax(0,7fr)_minmax(0,3fr)]">
                <div className="min-w-0">
                  <EquityCurve
                    data={detailMatchesRun ? snapshots : []}
                    sameStart={sameStartBenchmark}
                    sameStartDisplay={sameStartDisplay}
                    benchmarkMeta={activeBenchmark}
                    trades={detailMatchesRun ? trades : []}
                    benchmarkLoading={benchmarkPending}
                    benchmarkSource={benchmarkSource}
                    onBenchmarkSourceChange={refetchBenchmarkSource}
                  />
                  <p className="mt-2 text-caption text-ink-3">
                    {benchmarkPending ? "正在读取同起点基准…" : benchmarkComparison.disclosure}
                  </p>
                </div>
                <aside className="grid min-w-0 content-start gap-3">
                  <DrawdownPanel
                    episode={drawdownEpisode}
                    onViewRange={openDetailsForRange}
                  />
                  <ContributionSidePanel
                    highlights={contributionHighlights}
                    fees={activeSummary?.fees ?? null}
                    onOpenDiagnosis={() => setView("diagnosis")}
                  />
                </aside>
              </div>

              <div className="grid gap-3 lg:grid-cols-[minmax(0,1.3fr)_minmax(0,1fr)]">
                <MonthlyReturnsPanel
                  rows={monthly}
                  onSelectMonth={(row) =>
                    openDetailsForRange(
                      row.from,
                      row.to,
                      `月度 ${row.month}（实际 ${row.from} ~ ${row.to}）`
                    )
                  }
                />
                <section className="panel" aria-label="更多指标">
                  <header className="panel-head">
                    <h3 className="panel-title">胜率、盈亏比、费用与持仓</h3>
                  </header>
                  <div className="panel-body grid gap-2 text-body">
                    <div
                      className="grid grid-cols-2 gap-x-4 gap-y-2 text-caption"
                      role="group"
                      aria-label="回测表现与持仓摘要"
                    >
                      <div>
                        <div className="text-ink-3">胜率（已平仓生命周期）</div>
                        <div className="num mt-0.5 text-title text-ink">
                          {activeSummary?.win_rate != null
                            ? `${activeSummary.win_rate.toFixed(1)}%`
                            : "—"}
                        </div>
                      </div>
                      <div>
                        <div className="text-ink-3">净盈亏比（金额）</div>
                        <div className="num mt-0.5 text-title text-ink">
                          {activeSummary?.net_profit_ratio != null
                            ? activeSummary.net_profit_ratio.toFixed(2)
                            : activeSummary
                              ? "不可算"
                              : "—"}
                        </div>
                      </div>
                      <div>
                        <div className="text-ink-3">费用合计</div>
                        <div className="num mt-0.5 text-title text-ink">
                          {fmtMoney(activeSummary?.fees ?? null)}
                        </div>
                      </div>
                      <div>
                        <div className="text-ink-3">期末权益</div>
                        <div className="num mt-0.5 text-title text-ink">
                          {fmtMoney(latest?.total_equity ?? selectedRun.final_equity ?? null)}
                        </div>
                      </div>
                      <div>
                        <div className="text-ink-3">快照覆盖</div>
                        <div className="num mt-0.5 text-title text-ink">
                          {detailMatchesRun ? snapshots.length : "—"} 天
                        </div>
                      </div>
                      <div>
                        <div className="text-ink-3">已平仓 / 未平仓</div>
                        <div className="num mt-0.5 text-title text-ink">
                          {activeSummary?.closed_count ?? "—"} /{" "}
                          {activeSummary?.open_count ?? "—"}
                        </div>
                      </div>
                      <div className="col-span-2 min-w-0">
                        <div className="text-ink-3">当前持仓</div>
                        <div className="num mt-0.5 break-words text-title text-ink">
                          {latest?.position_code
                            ? `${latest.position_code} ${latest.position_name}`
                            : detailMatchesRun
                              ? "空仓"
                              : "—"}
                        </div>
                      </div>
                    </div>
                    <CollapsibleSection title="展开更多指标与口径">
                      <div className="grid gap-3">
                        <AccountStats
                          run={selectedRun}
                          latest={latest}
                          summary={activeSummary}
                        />
                        <CurrentPosition latest={latest} />
                      </div>
                    </CollapsibleSection>
                  </div>
                </section>
              </div>
            </div>
          ) : null}

          {activeView === "diagnosis" && detailMatchesRun ? (
            <div className="grid gap-3">
              <AccountDiagnosis
                positions={detailMatchesRun ? positions : []}
                trades={detailMatchesRun ? trades : []}
                stats={detailMatchesRun ? positionStats : null}
                ledgerRows={activeSummary?.ledger_rows ?? null}
                highlights={contributionHighlights}
                episode={drawdownEpisode}
                monthly={monthly}
                groupsByDimension={groupsByDimension}
                groupDrilldowns={groupDrilldowns}
                topNegativeGroup={topNegativeBuyGroup}
                onSelectMonth={(row) =>
                  openDetailsForRange(
                    row.from,
                    row.to,
                    `月度 ${row.month}（实际 ${row.from} ~ ${row.to}）`
                  )
                }
                onViewRange={openDetailsForRange}
              />
              <EntryReasonStats stats={detailMatchesRun ? positionStats : null} />
            </div>
          ) : null}

          {activeView === "details" && detailMatchesRun ? (
            <DetailFiltersView
              filters={detailFilters}
              onApply={applyDetailFilters}
              onClear={clearDetailFilters}
              onBackToChart={backToOverviewChart}
              matched={{
                trades: filteredTrades.length,
                positions: filteredPositions.length,
                events: eventsPending ? null : filteredEvents.length,
              }}
              totals={{
                trades: detailMatchesRun ? trades.length : 0,
                positions: detailMatchesRun ? positions.length : 0,
                events: eventsPending ? null : events.length,
              }}
            >
              <TradesTable trades={filteredTrades} />
              <PositionsTable positions={filteredPositions} runId={runId ?? 0} />
              <AccountTimeline
                events={filteredEvents}
                positions={filteredPositions}
                loading={eventsPending}
              />
            </DetailFiltersView>
          ) : null}

          {activeView === "experiments" && detailMatchesRun ? (
            <div className="grid gap-3">
              <RunComparePanel
                currentRun={selectedRun}
                runs={runs}
                compareId={compareId}
                onChangeCompare={updateCompare}
              />
              <ExperimentPanel runId={selectedRun.id} isUserStrategy={selectedIsUser} />
            </div>
          ) : null}
            </>
          )}
        </div>
      ) : runs.length > 0 ? (
        <AccountViewSkeleton view={activeView} includeChrome />
      ) : null}
    </>
  );
}
