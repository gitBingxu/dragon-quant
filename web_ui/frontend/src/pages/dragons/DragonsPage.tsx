import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchDragons } from "../../api/dragons";
import type {
  Dragon,
  DragonFilters,
  ReviewCaliber,
  Summary,
} from "../../api/dragons";
import { fetchAllAccountRuns, type AccountRun } from "../../api/account";
import { fetchScanQuality, type ScanQuality } from "../../api/research";
import { fetchReviewJobStatus } from "../../api/review";
import { PageHeader } from "../../components/PageHeader";
import { EmptyState } from "../../components/EmptyState";
import { HintIcon } from "../../components/HintIcon";
import { ScanQualityPanel } from "../../components/ScanQualityPanel";
import { SkeletonDataTable } from "../../components/Skeleton";
import { IconAlert } from "../../components/icons-extra";
import {
  DEFAULT_DRAGON_STATUS,
  dragonStatusLabel,
  effectiveCaliber,
  filterDragonsByStatus,
  normalizeDragonStatus,
  resolveSortField,
} from "../../lib/caliber";
import { formatDateInput } from "../../lib/format";
import {
  filterByTrendPeriod,
  periodFilterLabel,
  type Horizon,
  type SelectionTrendPoint,
} from "../../lib/scanCompute";
import { Link, navigate, useSearchParams } from "../../router";
import { SummaryCards } from "./SummaryCards";
import { RecentDragons } from "./RecentDragons";
import { SelectionTrend } from "./SelectionTrend";
import { FilterBar } from "./FilterBar";
import { DragonTable } from "./DragonTable";
import { DragonDetailDrawer } from "./DragonDetailDrawer";
import {
  useIncrementalReview,
  type ReviewRefreshResult,
} from "./ReviewJobControl";

/** 前端固定 v2；页面不再读取 ?source query（旧 v1 深链按 v2 渲染）。 */
const DEFAULT_FILTERS: DragonFilters = {
  review_caliber: "strict",
  status: DEFAULT_DRAGON_STATUS,
  // 默认只展示已完成；仍可切换「全部状态」或其它合法状态查看待回测/待重算。
  // 列表默认按入选日倒序：最新入选的龙头排在最前。
  sort_by: "trade_date",
  sort_dir: "desc",
};

const STORAGE_KEY = "dq.ui.selection.v1";
const DEFAULT_RANGE_DAYS = 60;

interface SortState {
  by: string;
  dir: "asc" | "desc";
}

type DragonResponse = Awaited<ReturnType<typeof fetchDragons>>;

type LoadOutcome =
  | { kind: "ok"; resp: DragonResponse }
  | { kind: "stale" }
  | { kind: "error"; error: string };

function shiftDays(days: number): string {
  const date = new Date();
  date.setDate(date.getDate() - days);
  return formatDateInput(date);
}

function todayInput(): string {
  return formatDateInput(new Date());
}

function parseHorizon(raw: string | number | null | undefined): Horizon {
  const text = raw == null ? "" : String(raw);
  return text === "1" || text === "5" ? (Number(text) as Horizon) : 3;
}

function parseCaliber(raw: string | null | undefined): ReviewCaliber {
  return raw === "loose" ? "loose" : "strict";
}

interface StoredSelection {
  filters?: Partial<DragonFilters>;
  horizon?: Horizon;
  trendGranularity?: "week" | "month";
}

function parseTrendGranularity(raw: string | null | undefined): "week" | "month" | null {
  if (raw === "month") return "month";
  if (raw === "week") return "week";
  return null;
}

/** 服务端请求条件指纹（不含仅客户端生效的 status）。 */
function selectionQueryKey(filters: DragonFilters): string {
  const source = filters as unknown as Record<string, unknown>;
  const normalized: Record<string, unknown> = {};
  for (const key of Object.keys(source).sort()) {
    if (key === "status") continue;
    normalized[key] = source[key] ?? "";
  }
  return JSON.stringify(normalized);
}

type QueryLoadingMode = "skeleton" | "updating" | null;

function readStoredSelection(): StoredSelection | null {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as StoredSelection;
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

function writeStoredSelection(payload: StoredSelection) {
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
  } catch {
    // 隐私模式下无 sessionStorage：只影响跨中心记忆，不影响本次查询。
  }
}

function resolveInitialState(): {
  filters: DragonFilters;
  horizon: Horizon;
  trendGranularity: "week" | "month";
  periodFilter: string | null;
} {
  const params = new URLSearchParams(window.location.search);
  const stored = readStoredSelection();
  const storedFilters = stored?.filters ?? {};
  const dateFrom =
    params.get("date_from") ||
    storedFilters.date_from ||
    shiftDays(DEFAULT_RANGE_DAYS);
  const dateTo = params.get("date_to") || storedFilters.date_to || todayInput();
  const caliber = parseCaliber(
    params.get("caliber") || params.get("review_caliber") || storedFilters.review_caliber
  );
  const filters: DragonFilters = {
    ...DEFAULT_FILTERS,
    ...storedFilters,
    date_from: dateFrom,
    date_to: dateTo,
    review_caliber: caliber,
    status: normalizeDragonStatus(storedFilters.status, caliber),
    sort_by: DEFAULT_FILTERS.sort_by,
    sort_dir: DEFAULT_FILTERS.sort_dir,
  };
  return {
    filters,
    horizon: parseHorizon(params.get("horizon") || stored?.horizon),
    trendGranularity:
      parseTrendGranularity(params.get("trend")) ??
      (stored?.trendGranularity === "month" ? "month" : "week"),
    periodFilter: params.get("period") || null,
  };
}

function buildSelectionUrl(
  filters: DragonFilters,
  horizon: Horizon,
  keepFrom?: URLSearchParams
): string {
  const params = new URLSearchParams(keepFrom?.toString() ?? "");
  if (filters.date_from) params.set("date_from", String(filters.date_from));
  else params.delete("date_from");
  if (filters.date_to) params.set("date_to", String(filters.date_to));
  else params.delete("date_to");
  params.set("caliber", effectiveCaliber(filters.review_caliber));
  params.set("horizon", String(horizon));
  return `/?${params.toString()}`;
}

export function DragonsPage() {
  const search = useSearchParams();
  const searchString = search.toString();
  const initialRef = useRef(resolveInitialState());
  const initial = initialRef.current;
  const [summary, setSummary] = useState<Summary | null>(null);
  const [coverage, setCoverage] = useState<Summary | null>(null);
  const [filters, setFilters] = useState<DragonFilters>(initial.filters);
  const [appliedRange, setAppliedRange] = useState<{
    dateFrom: string;
    dateTo: string;
  }>({
    dateFrom: String(initial.filters.date_from ?? ""),
    dateTo: String(initial.filters.date_to ?? ""),
  });
  const [horizon, setHorizon] = useState<Horizon>(initial.horizon);
  const [trendGranularity, setTrendGranularity] = useState<"week" | "month">(
    initial.trendGranularity
  );
  const [periodFilter, setPeriodFilter] = useState<string | null>(
    initial.periodFilter
  );
  const [rangeOpen, setRangeOpen] = useState(false);
  const [rawData, setRawData] = useState<Dragon[]>([]);
  const [trends, setTrends] = useState<{
    week: SelectionTrendPoint[];
    month: SelectionTrendPoint[];
  }>({ week: [], month: [] });
  const [queryLoadingMode, setQueryLoadingMode] = useState<QueryLoadingMode>("skeleton");
  const [sort, setSort] = useState<SortState>({ by: "trade_date", dir: "desc" });
  const [responseCaliber, setResponseCaliber] = useState<ReviewCaliber>("strict");
  const [appliedStatus, setAppliedStatus] = useState<string>(() =>
    normalizeDragonStatus(
      initial.filters.status,
      effectiveCaliber(initial.filters.review_caliber)
    )
  );
  const [error, setError] = useState<string | null>(null);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [selected, setSelected] = useState<{ date: string; code: string } | null>(null);
  // 本次页面会话内是否启动过回测：成功后 pending 归零也要保留结果反馈。
  const [reviewSessionActive, setReviewSessionActive] = useState(false);

  // 扫描质量独立请求：失败只影响诊断区，不清空最终入榜榜单。
  const [quality, setQuality] = useState<ScanQuality | null>(null);
  const [qualityLoading, setQualityLoading] = useState(true);
  const [qualityError, setQualityError] = useState<string | null>(null);
  const [qualityLoadedKey, setQualityLoadedKey] = useState<string | null>(null);
  const [qualityErrorKey, setQualityErrorKey] = useState<string | null>(null);
  const [qualityRetry, setQualityRetry] = useState(0);
  const qualitySeq = useRef(0);

  // 同期回测对照（按当前选中区间懒加载重叠批次）。
  const [syncOpen, setSyncOpen] = useState(false);
  const [syncRuns, setSyncRuns] = useState<AccountRun[] | null>(null);
  const [syncLoading, setSyncLoading] = useState(false);
  const [syncError, setSyncError] = useState<string | null>(null);

  // 单调递增的请求序号：只接受最后一次查询的响应，防止慢的旧请求覆盖新结果。
  const requestSeq = useRef(0);
  const initialised = useRef(false);
  const loadedQueryKey = useRef<string | null>(null);
  // 最近一次真正提交的筛选：回测作业完成后按它刷新，保留用户当前筛选。
  const appliedFilters = useRef<DragonFilters>(initial.filters);
  const tableAnchor = useRef<HTMLDivElement>(null);

  const load = useCallback(async (next: DragonFilters): Promise<LoadOutcome> => {
    const seq = ++requestSeq.current;
    const nextCaliber = effectiveCaliber(next.review_caliber);
    const nextStatus = normalizeDragonStatus(next.status, nextCaliber);
    const normalizedNext: DragonFilters = {
      ...next,
      review_caliber: nextCaliber,
      status: nextStatus,
    };
    appliedFilters.current = normalizedNext;
    // 状态由客户端按服务端 derived_status 精炼过滤，不把 status 传给 /api/dragons。
    const requestFilters: DragonFilters = { ...normalizedNext };
    delete requestFilters.status;
    const requestKey = selectionQueryKey(requestFilters);
    setQueryLoadingMode(
      loadedQueryKey.current === requestKey ? "updating" : "skeleton"
    );
    try {
      const resp = await fetchDragons(requestFilters);
      if (seq !== requestSeq.current) return { kind: "stale" };
      setRawData(resp.data || []);
      setSummary(resp.summary);
      setCoverage(resp.coverage ?? null);
      const analysisTrends = resp.analysis?.trends;
      setTrends({
        week: analysisTrends?.week ?? [],
        month: analysisTrends?.month ?? [],
      });
      setResponseCaliber(nextCaliber);
      setAppliedStatus(nextStatus);
      setSort({ by: normalizedNext.sort_by, dir: normalizedNext.sort_dir as "asc" | "desc" });
      loadedQueryKey.current = requestKey;
      setQueryLoadingMode(null);
      setError(null);
      return { kind: "ok", resp };
    } catch (exc) {
      if (seq !== requestSeq.current) return { kind: "stale" };
      // 刷新失败保留最近一次有效数据（不制造伪空态），只显示错误。
      setQueryLoadingMode(null);
      setError(exc instanceof Error ? exc.message : String(exc));
      return {
        kind: "error",
        error: exc instanceof Error ? exc.message : String(exc),
      };
    }
  }, []);

  useEffect(() => {
    if (initialised.current) return;
    initialised.current = true;
    const next = initialRef.current.filters;
    writeStoredSelection({
      filters: next,
      horizon: initialRef.current.horizon,
      trendGranularity: initialRef.current.trendGranularity,
    });
    load(next);
  }, [load]);

  // 扫描质量独立请求（与 dragons 请求互不阻塞）。
  useEffect(() => {
    const seq = ++qualitySeq.current;
    const rangeKey = `${appliedRange.dateFrom}|${appliedRange.dateTo}`;
    if (!appliedRange.dateFrom || !appliedRange.dateTo) {
      setQualityLoading(false);
      return;
    }
    setQualityLoading(true);
    setQualityError(null);
    setQualityErrorKey(null);
    setQuality(null);
    fetchScanQuality(appliedRange.dateFrom, appliedRange.dateTo)
      .then((payload) => {
        if (seq !== qualitySeq.current) return;
        setQuality(payload);
        setQualityLoadedKey(rangeKey);
      })
      .catch((exc: unknown) => {
        if (seq !== qualitySeq.current) return;
        setQuality(null);
        setQualityLoadedKey(null);
        setQualityError(exc instanceof Error ? exc.message : String(exc));
        setQualityErrorKey(rangeKey);
      })
      .finally(() => {
        if (seq === qualitySeq.current) setQualityLoading(false);
      });
  }, [appliedRange.dateFrom, appliedRange.dateTo, qualityRetry]);

  // URL 外部变化（返回/前进或跨中心带入同期区间）同步到选股状态。
  useEffect(() => {
    const params = new URLSearchParams(searchString);
    if (!params.has("date_from") && !params.has("date_to")) return;
    const nextFrom = params.get("date_from") || appliedRange.dateFrom;
    const nextTo = params.get("date_to") || appliedRange.dateTo;
    const nextCaliber = parseCaliber(
      params.get("caliber") || params.get("review_caliber") || appliedFilters.current.review_caliber
    );
    const nextHorizon = parseHorizon(params.get("horizon"));
    if (params.has("horizon") && nextHorizon !== horizon) setHorizon(nextHorizon);
    const urlTrend = parseTrendGranularity(params.get("trend"));
    if (urlTrend && urlTrend !== trendGranularity) {
      setTrendGranularity(urlTrend);
    }
    if (params.has("period")) {
      setPeriodFilter(params.get("period") || null);
    } else if (urlTrend) {
      setPeriodFilter(null);
    }
    if (
      nextFrom !== appliedRange.dateFrom ||
      nextTo !== appliedRange.dateTo ||
      nextCaliber !== effectiveCaliber(appliedFilters.current.review_caliber)
    ) {
      const next: DragonFilters = {
        ...appliedFilters.current,
        date_from: nextFrom,
        date_to: nextTo,
        review_caliber: nextCaliber,
        status: normalizeDragonStatus(appliedFilters.current.status, nextCaliber),
      };
      setFilters(next);
      setPeriodFilter(null);
      setAppliedRange({ dateFrom: nextFrom, dateTo: nextTo });
      writeStoredSelection({
        filters: next,
        horizon: nextHorizon,
        trendGranularity,
      });
      load(next);
    }
  }, [
    searchString,
    appliedRange.dateFrom,
    appliedRange.dateTo,
    horizon,
    trendGranularity,
    load,
  ]);

  // 只读探针：运行中及最近完成均保留状态区，pending 归零刷新也不丢结果。
  useEffect(() => {
    let active = true;
    fetchReviewJobStatus()
      .then((payload) => {
        const finished = Date.parse(payload.last_run?.finished_at ?? "");
        const recentTerminal =
          (payload.state === "succeeded" || payload.state === "failed") &&
          Number.isFinite(finished) &&
          Date.now() - finished >= 0 &&
          Date.now() - finished <= 10 * 60 * 1000;
        if (active && (payload.state === "running" || recentTerminal)) {
          setReviewSessionActive(true);
        }
      })
      .catch(() => {
        // 状态读取失败不影响页面；点击回测会通过 409 自动挂接。
      });
    return () => {
      active = false;
    };
  }, []);

  const onChange = useCallback((patch: Partial<DragonFilters>) => {
    setFilters((prev) => ({ ...prev, ...patch }));
  }, []);

  const applyFilters = useCallback(
    (next: DragonFilters, opts?: { preserveFrom?: boolean }) => {
      const from = String(next.date_from ?? "").trim();
      const to = String(next.date_to ?? "").trim();
      if (from && to && from > to) {
        setValidationError("日期区间无效：起始日期不能晚于结束日期。");
        return;
      }
      setValidationError(null);
      setPeriodFilter(null);
      const caliber = effectiveCaliber(next.review_caliber);
      const normalized: DragonFilters = {
        ...next,
        date_from: from,
        date_to: to,
        review_caliber: caliber,
        status: normalizeDragonStatus(next.status, caliber),
        sort_by: DEFAULT_FILTERS.sort_by,
        sort_dir: DEFAULT_FILTERS.sort_dir,
      };
      appliedFilters.current = normalized;
      setFilters(normalized);
      setAppliedRange({ dateFrom: from, dateTo: to });
      setSort({ by: normalized.sort_by, dir: "desc" });
      writeStoredSelection({
        filters: normalized,
        horizon,
        trendGranularity,
      });
      const params = new URLSearchParams(searchString);
      const keep = opts?.preserveFrom ? params : new URLSearchParams();
      navigate(buildSelectionUrl(normalized, horizon, keep), { replace: true });
      load(normalized);
    },
    [horizon, load, searchString, trendGranularity]
  );

  const onSearch = useCallback(() => {
    applyFilters(filters);
  }, [applyFilters, filters]);

  const onReset = useCallback(() => {
    const next: DragonFilters = {
      ...DEFAULT_FILTERS,
      date_from: shiftDays(DEFAULT_RANGE_DAYS),
      date_to: todayInput(),
    };
    applyFilters(next);
  }, [applyFilters]);

  const onCaliberSegment = useCallback(
    (caliber: ReviewCaliber) => {
      const patch: Partial<DragonFilters> = { review_caliber: caliber };
      const next = {
        ...filters,
        ...patch,
        status: normalizeDragonStatus(appliedStatus, caliber),
      };
      applyFilters(next);
    },
    [applyFilters, appliedStatus, filters]
  );

  const onHorizonChange = useCallback(
    (next: Horizon) => {
      setHorizon(next);
      writeStoredSelection({
        filters: appliedFilters.current,
        horizon: next,
        trendGranularity,
      });
      navigate(buildSelectionUrl(appliedFilters.current, next, search), {
        replace: true,
      });
    },
    [search, trendGranularity]
  );

  const onTrendGranularityChange = useCallback(
    (next: "week" | "month") => {
      setTrendGranularity(next);
      setPeriodFilter(null);
      writeStoredSelection({
        filters: appliedFilters.current,
        horizon,
        trendGranularity: next,
      });
      const params = new URLSearchParams(searchString);
      params.delete("period");
      params.set("trend", next);
      navigate(buildSelectionUrl(appliedFilters.current, horizon, params), {
        replace: true,
      });
    },
    [horizon, searchString]
  );

  const onSelectTrendPeriod = useCallback(
    (key: string | null) => {
      setPeriodFilter(key);
      const params = new URLSearchParams(searchString);
      params.set("trend", trendGranularity);
      if (key) params.set("period", key);
      else params.delete("period");
      navigate(buildSelectionUrl(appliedFilters.current, horizon, params), {
        replace: true,
      });
    },
    [horizon, searchString, trendGranularity]
  );

  const loadSyncRuns = useCallback(async () => {
    setSyncLoading(true);
    setSyncError(null);
    try {
      const resp = await fetchAllAccountRuns();
      setSyncRuns(resp.data || []);
    } catch (exc) {
      setSyncRuns(null);
      setSyncError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setSyncLoading(false);
    }
  }, []);

  const onSort = useCallback((by: string) => {
    setSort((prev) => ({
      by,
      dir: prev.by === by && prev.dir === "desc" ? "asc" : "desc",
    }));
  }, []);

  const sortedData = useMemo(() => {
    const { by, dir } = sort;
    // 逻辑排序键按已加载数据的口径取物理字段，避免「显示宽松值、按严格值排」。
    const field = resolveSortField(responseCaliber, by);
    const arr = [...rawData];
    arr.sort((a, b) => {
      let va: string | number = -Infinity;
      let vb: string | number = -Infinity;
      const ra = a[field];
      const rb = b[field];
      if (ra != null) va = typeof ra === "string" ? ra.toLowerCase() : (ra as number);
      if (rb != null) vb = typeof rb === "string" ? rb.toLowerCase() : (rb as number);
      if (va < vb) return dir === "asc" ? -1 : 1;
      if (va > vb) return dir === "asc" ? 1 : -1;
      // 同日多行按综合分倒序兜底，避免翻页时行序抖动。
      if (by === "trade_date") {
        const sa = a.composite_score ?? -Infinity;
        const sb = b.composite_score ?? -Infinity;
        if (sa !== sb) return sa < sb ? 1 : -1;
      }
      return 0;
    });
    return arr;
  }, [rawData, sort, responseCaliber]);

  const trendPoints = useMemo(
    () => trends[trendGranularity] ?? [],
    [trends, trendGranularity]
  );

  const statusFilteredData = useMemo(
    () => filterDragonsByStatus(sortedData, appliedStatus),
    [sortedData, appliedStatus]
  );

  const displayedData = useMemo(
    () => filterByTrendPeriod(statusFilteredData, periodFilter, trendGranularity),
    [statusFilteredData, periodFilter, trendGranularity]
  );

  const onShowAllStatuses = useCallback(() => {
    applyFilters({ ...appliedFilters.current, status: "" });
  }, [applyFilters]);

  const overlappingRuns = useMemo(() => {
    if (!syncRuns) return [];
    const from = appliedRange.dateFrom;
    const to = appliedRange.dateTo;
    return syncRuns
      .map((run) => ({
        run,
        overlapFrom: run.date_from > from ? run.date_from : from,
        overlapTo: run.date_to < to ? run.date_to : to,
      }))
      .filter((item) => item.overlapFrom <= item.overlapTo)
      .sort((a, b) => b.run.date_to.localeCompare(a.run.date_to));
  }, [syncRuns, appliedRange.dateFrom, appliedRange.dateTo]);

  // 待回测计数未知（加载中 / 失败）时为 null：入口不出现。
  const pendingCount = summary
    ? (summary.derived_pending ?? summary.pending ?? 0)
    : null;

  const onReviewFinished = useCallback(async (): Promise<ReviewRefreshResult> => {
    const outcome = await load(appliedFilters.current);
    if (outcome.kind === "stale") {
      return { refreshed: false, stale: true };
    }
    if (outcome.kind === "error") {
      return { refreshed: false, error: outcome.error };
    }
    const cov = outcome.resp.coverage;
    return {
      refreshed: true,
      remaining: cov ? (cov.derived_pending ?? cov.pending ?? null) : null,
    };
  }, [load]);

  // 待回测入口：按钮进「待回测」标签行，状态文案留在卡片底部。
  // 本次会话启动过作业时即使 pending 归零也保持挂接与结果反馈。
  const review = useIncrementalReview({
    pending: pendingCount,
    onFinished: onReviewFinished,
    onSessionStart: () => setReviewSessionActive(true),
    enabled:
      reviewSessionActive || (pendingCount != null && pendingCount > 0),
  });

  const fromAccount = search.get("from") === "account";
  const returnRunId = search.get("run_id");
  const returnAccountHref = (() => {
    if (!returnRunId) return null;
    const params = new URLSearchParams();
    params.set("run_id", returnRunId);
    const mapping: Array<[string, string]> = [
      ["back_view", "view"],
      ["back_compare", "compare"],
      ["back_date_from", "date_from"],
      ["back_date_to", "date_to"],
      ["back_code", "code"],
      ["back_side", "side"],
      ["back_reason", "reason"],
      ["back_buy_reason", "buy_reason"],
      ["back_sell_reason", "sell_reason"],
      ["back_filter_origin", "filter_origin"],
    ];
    for (const [fromKey, toKey] of mapping) {
      const value = search.get(fromKey);
      if (value) params.set(toKey, value);
    }
    if (!params.has("view")) params.set("view", "overview");
    params.set("from", "selection");
    params.set("sel_from", appliedRange.dateFrom);
    params.set("sel_to", appliedRange.dateTo);
    params.set("sel_caliber", effectiveCaliber(appliedFilters.current.review_caliber));
    params.set("sel_horizon", String(horizon));
    params.set("sel_trend", trendGranularity);
    if (periodFilter) params.set("sel_period", periodFilter);
    return `/account?${params.toString()}`;
  })();
  const selectionAccountHref = (runId: number): string => {
    const params = new URLSearchParams({
      run_id: String(runId),
      view: "overview",
      from: "selection",
      sel_from: appliedRange.dateFrom,
      sel_to: appliedRange.dateTo,
      sel_caliber: effectiveCaliber(appliedFilters.current.review_caliber),
      sel_horizon: String(horizon),
      sel_trend: trendGranularity,
    });
    if (periodFilter) params.set("sel_period", periodFilter);
    return `/account?${params.toString()}`;
  };

  const qualityRangeKey = `${appliedRange.dateFrom}|${appliedRange.dateTo}`;
  const qualityForPanel =
    qualityLoadedKey === qualityRangeKey ? quality : null;
  const qualityErrorForPanel =
    qualityErrorKey === qualityRangeKey ? qualityError : null;
  const qualityLoadingForPanel =
    Boolean(appliedRange.dateFrom && appliedRange.dateTo) &&
    (qualityLoading || (qualityLoadedKey !== qualityRangeKey && !qualityErrorForPanel));
  const queryInitialLoading = queryLoadingMode === "skeleton";
  const queryUpdating = queryLoadingMode === "updating";
  const displayCaliber = queryInitialLoading
    ? effectiveCaliber(appliedFilters.current.review_caliber)
    : responseCaliber;

  return (
    <>
      <PageHeader
        eyebrow="SELECTION · 选股策略"
        title="选股策略"
        actions={
          <>
            <Link to="/scans" className="btn btn-ghost">
              执行扫描
            </Link>
            <button
              type="button"
              className="btn btn-primary"
              aria-expanded={syncOpen}
              aria-controls="selection-sync-panel"
              onClick={() => {
                const next = !syncOpen;
                setSyncOpen(next);
                if (next) loadSyncRuns();
              }}
            >
              查看同期回测
            </button>
          </>
        }
      />

      {fromAccount ? (
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-normal-line bg-normal-soft px-3.5 py-2 text-caption text-normal-text">
          <span>
            来自操盘回测{returnRunId ? ` #${returnRunId}` : ""}的同期区间
            <span className="num ml-1">
              {appliedRange.dateFrom} ~ {appliedRange.dateTo}
            </span>
            ；日期重叠只用于定位复查方向，不能证明某笔交易来自某次扫描。
          </span>
          {returnAccountHref ? (
            <Link to={returnAccountHref} className="btn btn-subtle btn-sm">
              返回操盘批次
            </Link>
          ) : null}
        </div>
      ) : null}

      <section className="selection-controls panel mb-3">
        <button
          type="button"
          className="flex w-full items-center justify-between gap-2 px-3 py-1.5 text-left sm:hidden"
          aria-expanded={rangeOpen}
          aria-controls="selection-range-panel"
          onClick={() => setRangeOpen((prev) => !prev)}
        >
          <span className="min-w-0 truncate text-caption text-ink-2">
            入选区间{" "}
            <span className="num text-ink">
              {String(filters.date_from ?? appliedRange.dateFrom)} ~{" "}
              {String(filters.date_to ?? appliedRange.dateTo)}
            </span>
          </span>
          <span className="shrink-0 text-caption text-brand-bright">
            {rangeOpen ? "收起" : "调整区间"}
          </span>
        </button>
        <div
          id="selection-range-panel"
          className={`panel-body ${rangeOpen ? "flex" : "hidden sm:flex"} flex-wrap items-end gap-2.5 py-2 sm:py-2.5`}
        >
          <div className="hidden min-w-0 sm:block">
            <div className="text-caption font-semibold tracking-[0.08em] text-ink-3">
              入选日期区间
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-body text-ink-2">
              <span className="num text-ink">
                {String(filters.date_from ?? appliedRange.dateFrom)} ~{" "}
                {String(filters.date_to ?? appliedRange.dateTo)}
              </span>
              <span className="hidden sm:inline">默认近 {DEFAULT_RANGE_DAYS} 天 · 以入选日为轴</span>
            </div>
          </div>
          <div className="flex flex-wrap items-end gap-2">
            <label className="field">
              <span className="field-label">快速区间</span>
              <select
                className="select"
                aria-label="快速区间"
                defaultValue="60"
                onChange={(event) => {
                  const days = Number(event.currentTarget.value);
                  if (!Number.isFinite(days) || days <= 0) return;
                  applyFilters({
                    ...filters,
                    date_from: shiftDays(days),
                    date_to: todayInput(),
                  });
                }}
              >
                <option value="30">近 30 天</option>
                <option value="60">近 60 天</option>
                <option value="90">近 90 天</option>
              </select>
            </label>
            <label className="field">
              <span className="field-label">起始</span>
              <input
                className="input"
                type="date"
                aria-label="起始日期"
                value={String(filters.date_from ?? "")}
                onChange={(event) => onChange({ date_from: event.currentTarget.value })}
              />
            </label>
            <label className="field">
              <span className="field-label">结束</span>
              <input
                className="input"
                type="date"
                aria-label="结束日期"
                value={String(filters.date_to ?? "")}
                onChange={(event) => onChange({ date_to: event.currentTarget.value })}
              />
            </label>
            <button type="button" className="btn btn-primary" onClick={onSearch}>
              应用区间
            </button>
            <Link
              to={`/research?date_from=${encodeURIComponent(appliedRange.dateFrom)}&date_to=${encodeURIComponent(appliedRange.dateTo)}`}
              className="btn btn-ghost"
            >
              打开筛选诊断页
            </Link>
          </div>
        </div>
      </section>

      {validationError ? (
        <div className="alert-danger mb-3 flex items-center gap-2 rounded-lg px-3.5 py-2.5 text-body">
          <IconAlert size={15} />
          {validationError}
        </div>
      ) : null}

      {syncOpen ? (
        <section id="selection-sync-panel" className="panel mb-3">
          <header className="panel-head flex-wrap">
            <div className="min-w-0">
              <h2 className="panel-title">同期回测（按日期重叠）</h2>
              <p className="panel-desc">
                当前选股区间 <span className="num">{appliedRange.dateFrom} ~ {appliedRange.dateTo}</span>；
                列出实际覆盖期并由你选择。日期重叠不能证明交易来源于扫描，也不计算机会转化率或漏买损失。
              </p>
            </div>
            <button
              type="button"
              className="btn btn-subtle btn-sm"
              onClick={() => setSyncOpen(false)}
            >
              收起
            </button>
          </header>
          <div className="panel-body grid gap-2">
            {syncLoading ? (
              <p className="text-body text-ink-2">正在查找重叠回测…</p>
            ) : null}
            {syncError ? (
              <div className="alert-danger flex flex-wrap items-center justify-between gap-2 rounded-lg px-3.5 py-2.5 text-body">
                <span>回测列表加载失败：{syncError}</span>
                <button type="button" className="btn btn-ghost btn-sm" onClick={loadSyncRuns}>
                  重试
                </button>
              </div>
            ) : null}
            {!syncLoading && !syncError && syncRuns && overlappingRuns.length === 0 ? (
              <div className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2.5 text-body text-warning">
                所选区间 {appliedRange.dateFrom} ~ {appliedRange.dateTo} 没有日期重叠的历史回测；
                不会替换成最新批次。
                <div className="mt-2">
                  <Link to="/account?view=overview" className="btn btn-ghost btn-sm">
                    前往操盘策略查看全部批次
                  </Link>
                </div>
              </div>
            ) : null}
            {!syncLoading && !syncError && syncRuns && overlappingRuns.length > 0 ? (
              <div className="grid gap-2">
                {overlappingRuns.map(({ run, overlapFrom, overlapTo }) => (
                  <div
                    key={run.id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-hairline bg-raise px-3.5 py-2.5"
                  >
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-2 text-body text-ink">
                        <span className="num text-ink-3">#{run.id}</span>
                        <span className="font-semibold">
                          {run.display_name || run.strategy_name}
                        </span>
                        <span className="text-caption text-ink-2">
                          {run.strategy_name}
                        </span>
                      </div>
                      <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-caption text-ink-3">
                        <span>
                          实际覆盖{" "}
                          <span className="num">
                            {run.date_from} ~ {run.date_to}
                          </span>
                        </span>
                        <span>
                          重叠{" "}
                          <span className="num">
                            {overlapFrom} ~ {overlapTo}
                          </span>
                        </span>
                      </div>
                    </div>
                    <Link
                      to={selectionAccountHref(run.id)}
                      className="btn btn-primary btn-sm"
                    >
                      查看该同期回测
                    </Link>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        </section>
      ) : null}

      {error ? (
        <div className="alert-danger mb-3 flex flex-wrap items-center justify-between gap-2 rounded-lg px-3.5 py-2.5 text-body">
          <span className="flex items-center gap-2">
            <IconAlert size={15} />
            加载失败：{error}
            {summary ? "。入榜统计、趋势与明细保留上一次成功查询的结果。" : null}
          </span>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => load(appliedFilters.current)}
          >
            重试
          </button>
        </div>
      ) : null}

      <div
        className="selection-page-stack flex flex-col gap-3"
        aria-busy={queryInitialLoading || queryUpdating}
      >
        {queryUpdating ? (
          <span className="sr-only" role="status">
            正在更新筛选结果…
          </span>
        ) : null}
        <section className="panel" aria-label="最终入榜龙头概览">
          <header className="panel-head flex-wrap items-center">
            <div className="min-w-0">
              <h2 className="panel-title">
                最终入榜龙头 · {displayCaliber === "strict" ? "严格口径" : "宽松口径"}
              </h2>
              <p className="panel-desc">
                最终入榜经过 Top N 与五日去重；{displayCaliber === "strict" ? "严格口径默认展示" : "宽松口径仅作切换对照"}，成熟样本独立分母，与扫描全候选研究不可相减推算。
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <div className="seg" role="group" aria-label="最终入榜口径">
                <button
                  type="button"
                  className="seg-item"
                  data-active={displayCaliber === "strict"}
                  aria-pressed={displayCaliber === "strict"}
                  onClick={() => onCaliberSegment("strict")}
                >
                  严格口径
                </button>
                <button
                  type="button"
                  className="seg-item"
                  data-active={displayCaliber === "loose"}
                  aria-pressed={displayCaliber === "loose"}
                  onClick={() => onCaliberSegment("loose")}
                >
                  宽松口径
                </button>
              </div>
              <span className="hidden text-caption text-ink-3 sm:inline">
                宽松仅作切换对照，不等于入场可成交
              </span>
              <span className="sm:hidden">
                <HintIcon label="宽松口径仅作切换对照，不等于入场可成交" align="end">
                  宽松仅作切换对照，不等于入场可成交
                </HintIcon>
              </span>
            </div>
          </header>
          <div className="panel-body py-3">
            <SummaryCards
              summary={summary}
              coverage={coverage}
              caliber={displayCaliber}
              loading={queryInitialLoading}
              pendingHeader={review.action}
              pendingFooter={
                <>
                  {review.status}
                  {review.overlay}
                </>
              }
            />
          </div>
        </section>

        <div className="selection-overview-grid grid gap-3 lg:grid-cols-[minmax(0,1.5fr)_minmax(0,1fr)] lg:items-stretch">
          <ScanQualityPanel
            data={queryInitialLoading ? null : qualityForPanel}
            loading={queryInitialLoading || qualityLoadingForPanel}
            error={queryInitialLoading ? null : qualityErrorForPanel}
            onRetry={() => setQualityRetry((value) => value + 1)}
            horizon={horizon}
            onHorizonChange={onHorizonChange}
            title="筛选诊断 · 原始候选事后表现"
            compact
          />
          <SelectionTrend
            points={trendPoints}
            caliber={displayCaliber}
            summary={summary}
            granularity={trendGranularity}
            onGranularityChange={onTrendGranularityChange}
            activeKey={periodFilter}
            loading={queryInitialLoading}
            onSelect={(key) => {
              onSelectTrendPeriod(key);
              if (key && tableAnchor.current) {
                tableAnchor.current.scrollIntoView({ behavior: "smooth", block: "start" });
              }
            }}
          />
        </div>


        <div ref={tableAnchor} className="grid scroll-mt-20 gap-3">
          <FilterBar
            filters={filters}
            count={summary ? displayedData.length : null}
            loading={queryInitialLoading}
            onChange={onChange}
            onSearch={onSearch}
            onReset={onReset}
          />

        {periodFilter && !queryInitialLoading ? (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-brand-focus bg-brand-soft px-3.5 py-2 text-body text-brand-bright">
            <span>
              当前明细筛选：{periodFilterLabel(periodFilter, trendGranularity)}
              <span className="ml-2 text-ink-2">
                显示 {displayedData.length} / {statusFilteredData.length} 条
              </span>
            </span>
            <button
              type="button"
              className="btn btn-subtle btn-sm"
              onClick={() => onSelectTrendPeriod(null)}
            >
              清除期间筛选
            </button>
          </div>
        ) : null}

        {queryInitialLoading ? (
          <div className="panel overflow-hidden" aria-busy="true">
            <span className="sr-only" role="status">
              正在加载最终入榜明细…
            </span>
            <SkeletonDataTable rows={6} columns={14} minWidth={1220} footer />
          </div>
        ) : error && !summary ? (
          <div className="panel p-0">
            <EmptyState title="入榜明细暂不可用" description="请使用上方的重试按钮重新读取。" />
          </div>
        ) : displayedData.length === 0 && !error ? (
          <div className="panel p-0">
            {sortedData.length > 0 ? (
              <EmptyState
                title="当前筛选无匹配记录"
                description={`所选区间有 ${sortedData.length} 条最终入榜记录，但当前状态「${dragonStatusLabel(appliedStatus)}」${periodFilter ? "与期间筛选共同作用" : ""}下没有匹配；可查看全部状态或重置筛选。`}
                action={
                  <div className="flex flex-wrap items-center justify-center gap-2">
                    {appliedStatus ? (
                      <button
                        type="button"
                        className="btn btn-primary"
                        onClick={onShowAllStatuses}
                      >
                        查看全部状态
                      </button>
                    ) : null}
                    {periodFilter ? (
                      <button
                        type="button"
                        className="btn btn-ghost"
                        onClick={() => onSelectTrendPeriod(null)}
                      >
                        清除期间筛选
                      </button>
                    ) : null}
                    <button type="button" className="btn btn-ghost" onClick={onReset}>
                      重置筛选
                    </button>
                  </div>
                }
              />
            ) : (
              <EmptyState
                title="当前区间暂无最终入榜龙头"
                description="可调整入选日期区间，或显式执行扫描/增量回测后再查看；不会用其他批次冒充。"
                action={
                  <div className="flex flex-wrap items-center justify-center gap-2">
                    <Link to="/scans" className="btn btn-primary">
                      执行扫描
                    </Link>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => {
                        const next: DragonFilters = {
                          ...DEFAULT_FILTERS,
                          date_from: shiftDays(DEFAULT_RANGE_DAYS),
                          date_to: todayInput(),
                        };
                        applyFilters(next);
                      }}
                    >
                      重置近 60 天
                    </button>
                  </div>
                }
              />
            )}
          </div>
        ) : (
          <DragonTable
            data={displayedData}
            caliber={responseCaliber}
            sort={sort}
            onSort={onSort}
            onRowClick={(row) => setSelected({ date: row.trade_date, code: row.code })}
          />
        )}

        <RecentDragons
          loading={queryInitialLoading}
          onSelect={(date, code) => setSelected({ date, code })}
        />
        </div>
      </div>

      <DragonDetailDrawer
        selected={selected}
        caliber={responseCaliber}
        onClose={() => setSelected(null)}
      />
    </>
  );
}
