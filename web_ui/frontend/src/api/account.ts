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
