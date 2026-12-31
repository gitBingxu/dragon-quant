// 账户回测 API 类型与 fetch 封装（字段对齐 dragon_quant/review_account/storage.py）。

// 前端固定 v2：请求层补 source，页面不感知数据版本。
const ACCOUNT_SOURCE = "v2" as const;

export interface AccountRun {
  id: number;
  source: "v1" | "v2";
  display_name: string | null;
  strategy_name: string;
  strategy_params: Record<string, unknown>;
  date_from: string;
  date_to: string;
  initial_cash: number;
  /** 增量回测的收益率/指数曲线起点（基准最后收盘权益）；全量 run 为 null。 */
  base_equity: number | null;
  final_equity: number;
  total_return: number;
  max_drawdown: number;
  trade_count: number;
  win_rate: number | null;
  created_at: string;
  /** 链式增量：基准 run id（全量 run 为 null）。 */
  base_run_id?: number | null;
  /** 本段起点权益（增量=基准最后收盘权益；全量=初始资金）。 */
  start_equity?: number | null;
  start_positions?: AccountPositionSeed[];
  start_state_recorded?: boolean;
  start_peak_equity?: number | null;
  start_realized_pnl?: number | null;
  start_cash?: number | null;
  /** 运行质量/候选池/降级与版本元数据；旧 run 为空对象（unknown）。 */
  run_meta?: Record<string, unknown>;
}

export interface AccountPositionSeed {
  code: string;
  qty: number;
  cost: number;
  entry_price: number;
  entry_date: string;
  mark?: number | null;
  realized_pnl?: number;
}

export interface CreateAccountRunInput {
  name: string;
  date_from: string;
  date_to: string;
  initial_cash?: number;
  strategy_name?: string;
  /** 显式策略选择（覆盖保存选择）；省略时后端消费同一保存状态。 */
  strategy_id?: string;
  strategy_parameters?: Record<string, unknown>;
  /** 是否启用自动命名个股行情缓存（true 自动命名并优先本地命中/按需补采）。 */
  use_market_cache?: boolean;
}

export interface AccountSnapshot {
  trade_date: string;
  cash: number;
  market_value: number;
  total_equity: number;
  daily_return: number;
  cumulative_return: number;
  drawdown: number;
  position_code: string;
  position_name: string;
  position_qty: number;
  position_cost: number | null;
  position_market_price: number | null;
  position_unrealized_return: number | null;
}

export interface AccountBenchmarkPoint {
  trade_date: string;
  close: number;
  total_equity: number;
  cumulative_return: number;
}

export interface AccountTrade {
  trade_date: string;
  code: string;
  name: string;
  side: "BUY" | "SELL";
  price: number;
  qty: number;
  amount: number;
  fee: number;
  realized_pnl: number | null;
  cash_after: number;
  position_after: number;
  reason_code: string;
  reason_text: string;
  signal: Record<string, unknown>;
}

export interface AccountTimelineEvent {
  event_date: string;
  event_type: "BUY" | "SELL" | "HOLD" | "IDLE";
  code: string;
  name: string;
  title: string;
  detail: string;
  reason_code: string;
  cash: number | null;
  total_equity: number | null;
  signal: Record<string, unknown>;
}

export interface AccountPosition {
  code: string;
  name: string;
  entry_date: string;
  entry_price: number;
  qty: number;
  entry_reason_code: string;
  entry_signal: Record<string, unknown>;
  exit_date: string;
  exit_price: number;
  exit_reason_code: string;
  exit_signal: Record<string, unknown>;
  realized_return: number;
  hold_days: number;
  status: string;
  post_exit_max_return: number | null;
  post_exit_max_drawdown: number | null;
  post_exit_window_days: number | null;
  /** 精确金额与跨段归因（旧 run 为 null / false）。 */
  initial_cost?: number | null;
  realized_pnl?: number | null;
  period_pnl?: number | null;
  period_start_value?: number | null;
  inherited?: boolean;
}

export interface EntryReasonStatRow {
  reason_code: string;
  label: string;
  trades: number;
  wins: number;
  win_rate: number | null;
  avg_return: number | null;
  contribution: number | null;
  period_pnl?: number | null;
  /** 本段账本归入该买点的持仓批次数；真实空占位组为 0。 */
  period_codes?: number | null;
  realized_part?: number | null;
  unrealized_part?: number | null;
  codes?: number;
  has_open?: boolean;
}

export interface AccountPositionStats {
  initial_cash: number;
  /** 本段贡献分母（本段起点权益）。 */
  start_equity?: number;
  total_trades: number;
  /**
   * precise / period_pnl = 精确金额归因（入口分别返回 precise / summary 返回
   * period_pnl）；legacy_approximation = 旧数据近似；unknown = 旧数据缺期初估值；
   * not_provided = 接口未提供口径（不得当作精确）。
   */
  contribution_basis?:
    | "precise"
    | "period_pnl"
    | "legacy_approximation"
    | "unknown"
    | "not_provided";
  precise_attribution_count?: number;
  period_complete?: boolean;
  unknown_rows?: number;
  reconciliation?: {
    diff: number | null;
    within_tolerance: boolean;
    tolerance: number;
  } | null;
  rows: EntryReasonStatRow[];
}

export interface AccountLedgerRow {
  code: string;
  entry_reason_code: string;
  entry_date: string | null;
  start_qty: number;
  start_value: number;
  buy_qty: number;
  buy_cost: number;
  sell_qty: number;
  sell_net: number;
  end_qty: number;
  end_value: number | null;
  period_pnl: number | null;
  realized_part: number | null;
  unrealized_part: number | null;
  inherited: boolean;
  status: "open" | "closed" | string;
}

export interface AccountSummary {
  run_id: number | null;
  start_equity: number | null;
  final_equity: number | null;
  initial_cash: number | null;
  total_return: number | null;
  max_drawdown: number | null;
  sharpe: number | null;
  trade_count: number | null;
  closed_count: number;
  open_count: number;
  win_rate: number | null;
  wins: number;
  losses: number;
  avg_win_pct: number | null;
  avg_loss_pct: number | null;
  net_profit_ratio: number | null;
  expectancy_amount: number | null;
  fees: number;
  realized_amount: number;
  unrealized_amount: number | null;
  unrealized_basis?: "mark" | "unknown";
  largest_loss_amount: number | null;
  /** period_pnl = 精确金额归因；legacy_approximation = 旧数据近似；unknown = 旧数据缺期初估值。 */
  contribution_basis:
    | "precise"
    | "period_pnl"
    | "legacy_approximation"
    | "unknown"
    | "not_provided";
  /** 原始本段账本行（含继承仓/未平仓/部分卖出），期间贡献下钻使用。 */
  ledger_rows?: AccountLedgerRow[];
  reconciliation?: {
    diff: number | null;
    within_tolerance: boolean;
    tolerance: number;
  } | null;
  data_quality: string | null;
  run_meta: Record<string, unknown>;
}

export async function fetchAccountRuns(
  limit?: number
): Promise<{ data: AccountRun[]; count: number }> {
  const params = new URLSearchParams({ source: ACCOUNT_SOURCE });
  if (limit != null && Number.isFinite(limit) && limit > 0) {
    params.set("limit", String(Math.floor(limit)));
  }
  const res = await fetch("/api/account/runs?" + params.toString());
  if (!res.ok) throw new Error(`account runs ${res.status}`);
  return res.json();
}

/**
 * 按需取全历史批次：后端默认 limit=20 且没有 offset，只支持调大 limit。
 * 逐级放大 limit 直到返回条数小于请求上限，保证旧 run 深链、对比与策略历史可用。
 */
export async function fetchAllAccountRuns(): Promise<{
  data: AccountRun[];
  count: number;
}> {
  let limit = 50;
  let last: { data: AccountRun[]; count: number } = { data: [], count: 0 };
  for (let attempt = 0; attempt < 6; attempt += 1) {
    last = await fetchAccountRuns(limit);
    if (last.data.length < limit) return last;
    limit *= 3;
  }
  return last;
}

export async function createAccountRun(
  input: CreateAccountRunInput
): Promise<{ data: AccountRun; run_id: number }> {
  const res = await fetch("/api/account/runs", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...input, source: ACCOUNT_SOURCE }),
  });
  if (!res.ok) {
    let message = `account run create ${res.status}`;
    try {
      const body = await res.json();
      if (body?.error) message = String(body.error);
    } catch {
      // keep the status-based fallback
    }
    throw new Error(message);
  }
  return res.json();
}

export async function createIncrementalAccountRun(
  runId: number
): Promise<{ data: AccountRun; run_id: number }> {
  const res = await fetch("/api/account/runs/incremental", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ run_id: runId }),
  });
  if (!res.ok) {
    let message = `account run incremental ${res.status}`;
    try {
      const body = await res.json();
      if (body?.error) message = String(body.error);
    } catch {
      // keep the status-based fallback
    }
    throw new Error(message);
  }
  return res.json();
}

export async function deleteAccountRun(
  runId: number
): Promise<{ deleted: boolean; run_id: number }> {
  const params = new URLSearchParams({ run_id: String(runId) });
  const res = await fetch("/api/account/runs?" + params.toString(), {
    method: "DELETE",
  });
  if (!res.ok) {
    let message = `account run delete ${res.status}`;
    try {
      const body = await res.json();
      if (body?.error) message = String(body.error);
    } catch {
      // keep the status-based fallback
    }
    throw new Error(message);
  }
  return res.json();
}

export async function fetchAccountSnapshots(runId: number): Promise<{ data: AccountSnapshot[] }> {
  const params = new URLSearchParams({ run_id: String(runId) });
  const res = await fetch("/api/account/snapshots?" + params.toString());
  if (!res.ok) throw new Error(`account snapshots ${res.status}`);
  return res.json();
}

export async function fetchAccountBenchmark(
  runId: number,
  code = "SH000001"
): Promise<{ data: AccountBenchmarkPoint[]; code: string; name: string }> {
  const params = new URLSearchParams({ run_id: String(runId), code });
  const res = await fetch("/api/account/benchmark?" + params.toString());
  if (!res.ok) throw new Error(`account benchmark ${res.status}`);
  return res.json();
}

export async function fetchAccountTrades(runId: number): Promise<{ data: AccountTrade[] }> {
  const params = new URLSearchParams({ run_id: String(runId) });
  const res = await fetch("/api/account/trades?" + params.toString());
  if (!res.ok) throw new Error(`account trades ${res.status}`);
  return res.json();
}

export async function fetchAccountEvents(runId: number): Promise<{ data: AccountTimelineEvent[] }> {
  const params = new URLSearchParams({ run_id: String(runId) });
  const res = await fetch("/api/account/events?" + params.toString());
  if (!res.ok) throw new Error(`account events ${res.status}`);
  return res.json();
}

export async function fetchAccountPositions(
  runId: number
): Promise<{ data: AccountPosition[]; stats: AccountPositionStats }> {
  const params = new URLSearchParams({ run_id: String(runId) });
  const res = await fetch("/api/account/positions?" + params.toString());
  if (!res.ok) throw new Error(`account positions ${res.status}`);
  return res.json();
}

export async function fetchAccountSummary(
  runId: number
): Promise<{ data: AccountSummary; run: AccountRun }> {
  const params = new URLSearchParams({ run_id: String(runId) });
  const res = await fetch("/api/account/summary?" + params.toString());
  if (!res.ok) throw new Error(`account summary ${res.status}`);
  return res.json();
}

export interface AccountExperiment {
  id: number;
  base_run_id: number;
  created_at: string;
  experiment_version: string;
  status: string | null;
  request: Record<string, unknown>;
  report: Record<string, unknown>;
}

export async function fetchAccountExperiments(
  runId: number
): Promise<{ data: AccountExperiment[] }> {
  const params = new URLSearchParams({ run_id: String(runId) });
  const res = await fetch("/api/account/experiments?" + params.toString());
  if (!res.ok) throw new Error(`account experiments ${res.status}`);
  return res.json();
}

export async function createAccountExperiment(
  runId: number,
  sellRules: string[] = []
): Promise<{ data: Record<string, unknown> }> {
  const res = await fetch("/api/account/experiments", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ run_id: runId, sell_rules: sellRules, confirm: true }),
  });
  if (!res.ok) {
    let message = `account experiments ${res.status}`;
    try {
      const body = await res.json();
      if (body?.error) message = String(body.error);
    } catch {
      // keep the status-based fallback
    }
    throw new Error(message);
  }
  return res.json();
}

// ─── 共享 Python 分析结果（research account --view analysis）──────────────

export interface MonthlyReturnRow {
  month: string;
  from: string;
  to: string;
  baseEquity: number | null;
  endEquity: number | null;
  returnPct: number | null;
  boundary: boolean;
}

export interface DrawdownEpisode {
  hasData: boolean;
  hasDrawdown: boolean;
  amountPct: number | null;
  peakDate: string | null;
  peakEquity: number | null;
  troughDate: string | null;
  troughEquity: number | null;
  recoveryDate: string | null;
  recovered: boolean;
  endDate: string | null;
  durationPeakToTroughDays: number | null;
  durationToRecoveryDays: number | null;
  peakDateUnknown: boolean;
  ongoing: boolean;
}

export interface BenchmarkComparison {
  available: boolean;
  reason: "missing_data" | "missing_first" | "missing_last" | "invalid" | null;
  firstDate: string | null;
  lastDate: string | null;
  accountReturnPct: number | null;
  benchmarkReturnPct: number | null;
  diffPctPoints: number | null;
  startClose: number | null;
  endClose: number | null;
  forwardFillSuspected: boolean;
  disclosure: string;
}

export interface SameStartBenchmark {
  available: boolean;
  reason: "missing_data" | "missing_first" | "missing_last" | "invalid" | null;
  firstDate: string | null;
  lastDate: string | null;
  firstEquity: number | null;
  firstClose: number | null;
  lastClose: number | null;
  points: AccountBenchmarkPoint[];
  forwardFillSuspected: boolean;
  disclosure: string;
}

export type GroupDimension = "buy" | "sell" | "hold" | "stock";

export interface DiagnosticGroupRow {
  dimension: GroupDimension;
  key: string;
  label: string;
  count: number;
  wins: number;
  losses: number;
  flats: number;
  winRatePct: number | null;
  avgReturnPct: number | null;
  netPnlAmount: number | null;
  avgPnlAmount: number | null;
  amountKnown: number;
  amountCoverage: "realized_pnl" | "partial" | "none";
  profitLossRatio: number | null;
  smallSample: boolean;
  flags: string[];
}

export type ContributionPrecision =
  | "precise"
  | "approximate"
  | "unknown"
  | "unavailable";

export interface EntryContribution {
  reasonCode: string;
  label: string;
  periodPnl: number;
  trades: number;
  hasOpen: boolean;
}

export interface ContributionHighlights {
  precision: ContributionPrecision;
  note: string;
  topPositive: EntryContribution | null;
  topNegative: EntryContribution | null;
  concentrationPct: number | null;
  concentrationLabel: string | null;
  reconcilable: boolean;
}

export interface ContributionRankingRow extends EntryContribution {
  rank: number;
  positiveSharePct: number | null;
}

export interface GroupDrilldown {
  dimension: GroupDimension;
  key: string;
  label: string;
  positionIndexes: number[];
  match: {
    tradeIndexes: number[];
    ambiguous: boolean;
    reason: string | null;
    matchedPositions: number;
  };
}

export interface ComparisonSide {
  runId: number | null;
  label: string;
  dateFrom: string | null;
  dateTo: string | null;
  startEquity: number | null;
  initialCash: number | null;
  totalReturn: number | null;
  maxDrawdown: number | null;
  sharpe: number | null;
  fees: number | null;
  closedCount: number | null;
  dataQuality: string | null;
  runType: string;
  baseRunId: number | null;
  version: string | null;
  frozenIdentity: string | null;
  params: Record<string, unknown>;
  snapshotDays: number;
  snapshotDates: string[];
  startPositionsKnown: boolean;
  startPositions: string | null;
  startPositionsCount: number | null;
  startStateLabel: string;
  feeAssumption: string | null;
  incomplete?: boolean;
}

export interface RunComparison {
  comparable: boolean;
  reasons: string[];
  current: ComparisonSide;
  other: ComparisonSide;
  differences: Array<{
    field: string;
    current: string;
    other: string;
    difference: string | null;
    currentValue?: number | null;
    otherValue?: number | null;
    differenceValue?: number | null;
    valueUnit?: string;
    differenceUnit?: string;
  }>;
  warnings: string[];
}

export interface SameStartDisplayRow {
  trade_date: string;
  sameStartAccountPct: number | null;
  benchmarkCumulativeReturn: number | null;
  relativePct: number | null;
}

export interface BenchmarkAnalysis {
  source: "local" | "tdx";
  code: string;
  name: string;
  available: boolean;
  reason: string | null;
  detail?: string | null;
  coverage: Record<string, unknown>;
  points: AccountBenchmarkPoint[];
  comparison: BenchmarkComparison;
  same_start: SameStartBenchmark;
  same_start_display?: SameStartDisplayRow[];
}

export interface AccountAnalysisData {
  analysis_version: string;
  data_version?: string | null;
  run_id: number | null;
  available: boolean;
  empty_reason: string | null;
  run?: AccountRun | null;
  summary?: AccountSummary | null;
  positionStats?: AccountPositionStats | null;
  snapshots?: AccountSnapshot[];
  trades?: AccountTrade[];
  positions?: AccountPosition[];
  events?: AccountTimelineEvent[];
  monthlyReturns: MonthlyReturnRow[];
  drawdownEpisode: DrawdownEpisode;
  benchmark: BenchmarkAnalysis;
  benchmarkSource?: "local" | "tdx";
  contribution: {
    highlights: ContributionHighlights;
    ranking: ContributionRankingRow[];
    reconciliation?: AccountPositionStats["reconciliation"];
    contributionBasis?: string | null;
    periodComplete?: boolean;
    unknownRows?: number;
  };
  groups: Record<GroupDimension, DiagnosticGroupRow[]>;
  groupDrilldowns: Record<string, GroupDrilldown>;
  diagnosis: {
    topNegativeBuyGroup: DiagnosticGroupRow | null;
  };
  comparison: RunComparison | null;
  comparisonMeta: {
    compareRunId: number | null;
    available: boolean;
    reason: string | null;
  } | null;
  coverage: Record<string, unknown>;
  units: Record<string, string>;
  warnings: string[];
  meta: Record<string, unknown>;
}

export interface AccountAnalysisEnvelope {
  schema_version: string;
  ok: boolean;
  command: string;
  request: Record<string, unknown>;
  data: AccountAnalysisData;
  meta: Record<string, unknown>;
  warnings: string[];
  error: Record<string, unknown> | null;
}

export async function fetchAccountAnalysis(
  runId: number,
  options: {
    compareRunId?: number | null;
    benchmarkSource?: "local" | "tdx";
    includeRaw?: boolean;
  } = {}
): Promise<AccountAnalysisEnvelope> {
  const params = new URLSearchParams({
    run_id: String(runId),
    benchmark_source: options.benchmarkSource ?? "local",
  });
  if (options.compareRunId != null) {
    params.set("compare_run_id", String(options.compareRunId));
  }
  if (options.includeRaw === false) params.set("include_raw", "false");
  const res = await fetch("/api/research/account-analysis?" + params.toString());
  if (!res.ok) {
    let message = `account analysis ${res.status}`;
    try {
      const body = await res.json();
      const detail = body?.detail ?? body?.error;
      if (detail) message = String(detail);
    } catch {
      // keep status fallback
    }
    throw new Error(message);
  }
  return res.json();
}

// ─── 单票买卖点 BS 图（精确生命周期 + 日K/选定日5分钟） ─────────────────────
export type PositionChartTimePrecision = "intraday" | "day_only";
export type PositionChartMarkerSource = "trade" | "position_record";
export interface PositionChartMarker {
  id: string;
  side: "BUY" | "SELL";
  date: string;
  price: number | null;
  price_known: boolean;
  qty: number | null;
  qty_known: boolean;
  quantity_source: string;
  reason_code: string;
  reason_text: string;
  source: PositionChartMarkerSource;
  provenance_run_id: number;
  notes: string[];
  time_precision: PositionChartTimePrecision;
  execution_timestamp_ms: number | null;
  execution_time: string | null;
  execution_datetime: string | null;
  time_label: string | null;
  timezone: string;
  time_source: string;
  raw_fill_timestamp_ms: number | null;
  raw_decision_timestamp_ms: number | null;
  raw_fill_time_label: string | null;
  synthetic_time: boolean;
  time_issue: string | null;
  data_quality: string | null;
  signal_phase: string | null;
}
export interface PositionChartDailyBar {
  date: string;
  timestamp: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number; // API 原始股数（界面按 100 股/手显示；计算保持原始值）
  amount: number;
  chg: number;
  pct: number;
  turnover: number;
  price_basis: string;
  ma5: number | null;
  ma10: number | null;
  ma60: number | null;
}
export interface PositionChartIntradayBar {
  timestamp: number;
  date: string;
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number; // API 原始股数（界面按 100 股/手显示；VWAP 计算保持原始值）
  amount: number;
  turnover: number;
}
export interface PositionChartNamedCacheInfo {
  configured: boolean;
  name: string | null;
  cache_id: string | null;
  anchor_date: string | null;
  provider: string | null;
  status: string;
  detail: string | null;
}
export interface PositionChartMarketProvenance {
  source:
    | "named_cache"
    | "ordinary_market"
    | "ordinary_market_post_hoc"
    | "tdx_1min"
    | string;
  label: string;
  fallback: boolean;
  fallback_reason: string | null;
  anchor_date: string | null;
  named_cache: PositionChartNamedCacheInfo;
  notes: string[];
  post_hoc: boolean;
  resolution?: string;
  provider?: string;
  cache_hit?: boolean;
  fetch_meta?: Record<string, unknown> | null;
  requested_day?: string;
}
export interface PositionChartLegsProvenance {
  run_id: number;
  base_chain: number[];
  base_chain_limited: boolean;
  inherited: boolean;
  entry_source: PositionChartMarkerSource;
  exit_source: PositionChartMarkerSource;
  trade_leg_count: number;
  marker_count: number;
  notes: string[];
}
export interface PositionChartDailyCoverage {
  status: "ok" | "partial" | "missing_entry_bar" | string;
  entry_bar_available: boolean;
  exit_bar_available: boolean;
  pre_truncated: boolean;
  post_truncated: boolean;
  pre_available: number;
  post_available: number;
  pre_total: number;
  post_total: number;
  lifecycle_bar_count: number;
  missing_lifecycle_dates: string[];
  calendar_source: string;
  notes: string[];
}
export interface PositionChartDailyWindow {
  pre_requested: number;
  post_requested: number;
  pre_available: number;
  post_available: number;
  pre_total: number;
  post_total: number;
  bar_count: number;
  price_basis: string;
}
export interface PositionChartQfqProvenance {
  source: string;
  adjust: string;
  fq_type: string;
  label: string;
  provider: string;
  retrieval_date: string | null;
  history_window_start: string | null;
  history_window_end: string | null;
  history_start: string | null;
  history_end: string | null;
  requested_days: number;
  cache_hit: boolean;
  attempts: number;
  extended_attempts: number;
  warmup_bars_before_earliest: number;
  warmup_required_before_earliest: number;
  invalid_rows_filtered: number;
  notes: string[];
}
export interface PositionChartPreviousClose {
  value: number | null;
  date: string | null;
  basis: string;
  label: string;
  percentage_basis: string;
  note: string;
}
export interface PositionChartIntradayAveragePoint {
  timestamp: number;
  value: number;
}
export interface PositionChartIntradayAverage {
  status: "ok" | "unavailable" | string;
  reason: string | null;
  label: string;
  note: string | null;
  points: PositionChartIntradayAveragePoint[];
  resolution?: string;
  expected_bar_count?: number;
  first_bar_time?: string | null;
  basis: string;
  basis_label: string;
  auction_point: (PositionChartIntradayAveragePoint & {
    shares: number;
    amount: number;
  }) | null;
  connected_from_auction: boolean;
  notes: string[];
}
export interface PositionChartOpeningPrintRecord {
  trade_date: string;
  code: string;
  time: string;
  price: number;
  lots: number;
  shares: number;
  amount: number;
  source: string;
  retrieved_at: string;
  status: string;
  reason?: string | null;
  validation?: Record<string, unknown>;
}
export interface PositionChartOpeningAuctionOverlap {
  status: "included" | "excluded" | "unknown" | string;
  reason: string | null;
  inputs: Record<string, number | string | null> | null;
  tolerance: Record<string, number> | null;
  adjusted_first_bar: { volume: number; amount: number } | null;
  notes: string[];
  bars_match_daily?: boolean;
  plus_auction_match_daily?: boolean;
}
export interface PositionChartOpeningAuctionDisplay {
  kind: string;
  label: string;
  auction_time: string | null;
  placement_time: string;
  timestamp: number;
  price: number;
  lots: number;
  shares: number;
  amount: number;
  overlap_status: string;
  display_note: string;
}
export interface PositionChartOpeningAuctionEvidence {
  status: string;
  source: string;
  origin: string | null;
  cache_hit: boolean;
  reason: string | null;
  notes: string[];
}
export interface PositionChartOpeningAuction {
  status: string;
  available: boolean;
  record: PositionChartOpeningPrintRecord | null;
  evidence: PositionChartOpeningAuctionEvidence | null;
  cross_check: {
    status: string;
    official_open: number | null;
    delta: number | null;
    confirmable: boolean;
  } | null;
  price_sanity: {
    status: string;
    price: number;
    daily_open: number | null;
    daily_high: number | null;
    daily_low: number | null;
    within_daily_range: boolean | null;
  } | null;
  overlap: PositionChartOpeningAuctionOverlap;
  display: PositionChartOpeningAuctionDisplay | null;
  notes: string[];
}
export interface PositionChartDisplayFirstBar {
  index: number;
  timestamp: number | null;
  raw_volume: number;
  raw_amount: number;
  display_volume: number;
  display_amount: number;
  adjusted_for_auction: boolean;
  reason: string;
}
export interface PositionChartMarkerBasis {
  placement: string;
  price: string;
  note: string;
}
export interface PositionChartDailyData {
  bars: PositionChartDailyBar[];
  markers: PositionChartMarker[];
  selected_date: string | null;
  selected_date_reason: string;
  entry_bar_available: boolean;
  exit_bar_available: boolean;
  pre_truncated: boolean;
  post_truncated: boolean;
  missing_lifecycle_dates: string[];
  window: PositionChartDailyWindow;
  coverage: PositionChartDailyCoverage;
  marker_basis?: PositionChartMarkerBasis;
}
export interface PositionChartPosition {
  run_id: number;
  code: string;
  name: string;
  entry_date: string;
  exit_date: string;
  entry_price: number | null;
  exit_price: number | null;
  qty: number | null;
  realized_return: number | null;
  hold_days: number | null;
  status: string;
  inherited: boolean;
  entry_reason_code: string;
  exit_reason_code: string;
}
export interface PositionChartDailyResponse {
  position: PositionChartPosition;
  status: string;
  daily: PositionChartDailyData;
  provenance: {
    qfq: PositionChartQfqProvenance;
    market: PositionChartMarketProvenance;
    legs: PositionChartLegsProvenance;
  };
}
export interface PositionChartIntradayTimeframe {
  bar_interval_minutes: number;
  bar_timestamp: string;
  timezone: string;
  sessions: Array<{ start: string; end: string }>;
}
export interface PositionChartIntradayCoverage {
  bar_count: number;
  complete: boolean;
  expected_bar_count?: number;
  resolution?: string;
  named_cache_status: string | null;
  named_cache_detail: string | null;
}
export interface PositionChartResolutionFallback {
  used: boolean;
  requested: string;
  actual: string;
  reason: string | null;
  detail: string | null;
  attempt_status?: string;
}
export interface PositionChartIntradayError {
  code: string;
  message: string;
}
export interface PositionChartIntradayResponse {
  position: PositionChartPosition;
  date: string;
  status: "ok" | "unavailable" | string;
  resolution: "1min" | "5min" | string;
  requested_resolution?: string;
  resolution_fallback?: PositionChartResolutionFallback;
  timeframe: PositionChartIntradayTimeframe;
  bars: PositionChartIntradayBar[];
  markers: PositionChartMarker[];
  error: PositionChartIntradayError | null;
  coverage: PositionChartIntradayCoverage;
  previous_close: PositionChartPreviousClose;
  opening_auction: PositionChartOpeningAuction;
  display_first_bar: PositionChartDisplayFirstBar | null;
  average: PositionChartIntradayAverage;
  provenance: {
    qfq: PositionChartQfqProvenance;
    market: PositionChartMarketProvenance;
    legs: PositionChartLegsProvenance;
  };
}
export interface PositionChartQuery {
  run_id: number;
  code: string;
  entry_date: string;
  exit_date: string;
}
async function chartError(res: Response): Promise<Error> {
  let message = `position chart ${res.status}`;
  try {
    const body = await res.json();
    const code = body?.error ? String(body.error) : "";
    const detail = body?.detail ? String(body.detail) : "";
    if (code && detail) message = `${code}: ${detail}`;
    else if (detail) message = detail;
    else if (code) message = code;
  } catch {
    // keep status-based fallback
  }
  return new Error(message);
}
export async function fetchAccountPositionChart(
  query: PositionChartQuery,
  signal?: AbortSignal
): Promise<PositionChartDailyResponse> {
  const params = new URLSearchParams({
    run_id: String(query.run_id),
    code: query.code,
    entry_date: query.entry_date,
    exit_date: query.exit_date,
  });
  const res = await fetch("/api/account/position-chart?" + params.toString(), {
    signal,
  });
  if (!res.ok) throw await chartError(res);
  return res.json();
}
export async function fetchAccountPositionChartIntraday(
  query: PositionChartQuery & { date: string },
  signal?: AbortSignal
): Promise<PositionChartIntradayResponse> {
  const params = new URLSearchParams({
    run_id: String(query.run_id),
    code: query.code,
    entry_date: query.entry_date,
    exit_date: query.exit_date,
    date: query.date,
  });
  const res = await fetch(
    "/api/account/position-chart/intraday?" + params.toString(),
    { signal }
  );
  if (!res.ok) throw await chartError(res);
  return res.json();
}
