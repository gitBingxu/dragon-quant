// 账户表现的纯计算（零 React / DOM 依赖）。
// 口径对齐 dragon_quant/review_account/evaluation.py 与 web_ui/backend/compat.py：
// - Sharpe：相邻日权益收益、样本标准差（ddof=1）、252 日年化、无风险利率 0；
// - 月度收益：首月用已知期初权益，其后用上月末权益；区间为实际快照日期；
// - 回撤区间：前高 → 谷底 → 首次恢复前高；未恢复时截至期末；缺区间外前高不猜日期；
// - 相对基准：双方首末同日收盘收益率相减（百分点），缺首/尾指数不输出差额；
// - 分组与对账：卖点/持仓天数组只用已平仓 positions 的已实现数据。

import type {
  AccountBenchmarkPoint,
  AccountPosition,
  AccountPositionStats,
  AccountRun,
  AccountSnapshot,
  AccountSummary,
  AccountTimelineEvent,
  AccountTrade,
} from "../api/account";

function finite(value: unknown): number | null {
  if (value == null || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function mean(values: number[]): number | null {
  if (!values.length) return null;
  return values.reduce((sum, value) => sum + value, 0) / values.length;
}

export function computeSharpe(
  equities: Array<number | null | undefined>,
  periodsPerYear = 252,
  riskFree = 0
): number | null {
  if (!Array.isArray(equities) || equities.length < 2) return null;
  const series: number[] = [];
  for (const raw of equities) {
    // 严禁 Number(null) === 0：缺失权益必须返回不可计算，不能当 0 参与收益。
    if (raw == null || (raw as unknown) === "") return null;
    const value = Number(raw);
    if (!Number.isFinite(value)) return null;
    series.push(value);
  }
  if (!Number.isFinite(periodsPerYear) || periodsPerYear <= 0) return null;
  if (!Number.isFinite(riskFree)) return null;
  const returns: number[] = [];
  for (let index = 1; index < series.length; index += 1) {
    const previous = series[index - 1];
    if (previous === 0) return null;
    returns.push(series[index] / previous - 1);
  }
  if (returns.length < 2) return null;
  const avg = mean(returns);
  if (avg == null) return null;
  const variance =
    returns.reduce((sum, value) => sum + (value - avg) ** 2, 0) /
    (returns.length - 1);
  if (!Number.isFinite(variance) || variance <= 0) return null;
  const std = Math.sqrt(variance);
  const dailyRiskFree = riskFree / periodsPerYear;
  const value = ((avg - dailyRiskFree) / std) * Math.sqrt(periodsPerYear);
  return Number.isFinite(value) ? value : null;
}

export interface MonthlyReturnRow {
  month: string;
  from: string;
  to: string;
  baseEquity: number | null;
  endEquity: number | null;
  returnPct: number | null;
  boundary: boolean;
}

export function computeMonthlyReturns(
  snapshots: AccountSnapshot[],
  startEquity?: number | null
): MonthlyReturnRow[] {
  const ordered = snapshots
    .filter((row) => row && typeof row.trade_date === "string")
    .slice()
    .sort((a, b) => a.trade_date.localeCompare(b.trade_date));
  const buckets: Array<{ month: string; rows: AccountSnapshot[] }> = [];
  for (const row of ordered) {
    const month = row.trade_date.slice(0, 7);
    const last = buckets[buckets.length - 1];
    if (last && last.month === month) last.rows.push(row);
    else buckets.push({ month, rows: [row] });
  }
  let previousEnd = finite(startEquity);
  return buckets.map((bucket, index) => {
    const first = bucket.rows[0];
    const last = bucket.rows[bucket.rows.length - 1];
    const endEquity = finite(last.total_equity);
    const baseEquity = previousEnd;
    const returnPct =
      baseEquity != null && baseEquity > 0 && endEquity != null
        ? (endEquity / baseEquity - 1) * 100
        : null;
    previousEnd = endEquity != null ? endEquity : previousEnd;
    return {
      month: bucket.month,
      from: first.trade_date,
      to: last.trade_date,
      baseEquity,
      endEquity,
      returnPct,
      boundary: index === 0 || index === buckets.length - 1,
    };
  });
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

export function computeDrawdownEpisode(
  snapshots: AccountSnapshot[],
  startEquity?: number | null,
  options?: {
    startPeakEquity?: number | null;
    maxDrawdown?: number | null;
  }
): DrawdownEpisode {
  const ordered = snapshots
    .filter((row) => row && row.trade_date && finite(row.total_equity) != null)
    .slice()
    .sort((a, b) => a.trade_date.localeCompare(b.trade_date));
  if (!ordered.length) {
    return {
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
  }
  const knownStart = finite(startEquity);
  const knownStartPeak = finite(options?.startPeakEquity);
  const runningStart =
    knownStartPeak != null
      ? knownStartPeak
      : knownStart != null
        ? knownStart
        : finite(ordered[0].total_equity) ?? 0;

  let runningPeak = runningStart;
  let lastZeroIdx = -1;
  let maxDrawdownPct = 0;
  let troughIdx = -1;
  let troughPeakIdx = -1;
  let troughPeakEquity = runningPeak;
  const perRowDd: number[] = [];

  for (let index = 0; index < ordered.length; index += 1) {
    const equity = finite(ordered[index].total_equity) as number;
    const rawDrawdown = finite(ordered[index].drawdown);
    let drawdownPct: number;
    if (rawDrawdown != null) {
      drawdownPct = Math.min(0, rawDrawdown);
      if (drawdownPct >= -1e-9) {
        lastZeroIdx = index;
        // 峰值日权益应不小于滚动前高。
        runningPeak = Math.max(runningPeak, equity);
      }
    } else {
      if (equity > runningPeak + 1e-9) {
        runningPeak = equity;
        lastZeroIdx = index;
      }
      drawdownPct = runningPeak > 0 ? (equity / runningPeak - 1) * 100 : 0;
      if (drawdownPct >= -1e-9) lastZeroIdx = index;
    }
    perRowDd.push(drawdownPct);
    if (drawdownPct < maxDrawdownPct - 1e-9) {
      maxDrawdownPct = drawdownPct;
      troughIdx = index;
      troughPeakIdx = lastZeroIdx;
      troughPeakEquity = runningPeak;
    }
  }

  const lastIdx = ordered.length - 1;
  const reportedAmount = finite(options?.maxDrawdown);
  const amountPct =
    reportedAmount != null
      ? Math.min(0, reportedAmount)
      : maxDrawdownPct;
  if (troughIdx < 0 || amountPct >= -1e-9) {
    const firstDate = ordered[0].trade_date;
    const lastDate = ordered[lastIdx].trade_date;
    return {
      hasData: true,
      hasDrawdown: false,
      amountPct: 0,
      // 0 回撤时没有峰谷事件；用首个快照日作为观察到的峰值日，不虚构修复/谷底日期。
      peakDate: firstDate,
      peakEquity:
        knownStartPeak != null
          ? Math.max(knownStartPeak, runningPeak)
          : runningPeak,
      troughDate: null,
      troughEquity: null,
      recoveryDate: null,
      recovered: false,
      endDate: lastDate,
      durationPeakToTroughDays: null,
      durationToRecoveryDays: null,
      peakDateUnknown: false,
      ongoing: false,
    };
  }
  const troughEquity = finite(ordered[troughIdx].total_equity) as number;
  const peakKnown = troughPeakIdx >= 0 && lastZeroIdx >= 0;
  // 使用谷底前最后一个 drawdown≈0 的交易日作为峰日；若首日已处于回撤，
  // 说明前高在当前区间之前（旧增量批次的继承前高），日期必须写未知不猜测。
  let peakIdx = troughPeakIdx;
  if (peakIdx < 0) {
    for (let index = 0; index <= troughIdx; index += 1) {
      if (perRowDd[index] >= -1e-9) peakIdx = index;
    }
  }
  // 继承前高高于窗口内任何快照时，即使快照 drawdown 字段偏差为 0，也只写前高未知。
  if (
    peakIdx >= 0 &&
    knownStartPeak != null &&
    (finite(ordered[peakIdx].total_equity) ?? 0) < knownStartPeak - 1e-9
  ) {
    peakIdx = -1;
  }
  const peakDate = peakIdx >= 0 ? ordered[peakIdx].trade_date : null;
  const peakDateUnknown = peakDate == null;
  let peakEquity: number;
  if (peakIdx >= 0) {
    peakEquity = Math.max(runningPeak, troughPeakEquity, finite(ordered[peakIdx].total_equity) ?? 0);
    if (knownStartPeak != null) peakEquity = Math.max(peakEquity, knownStartPeak);
  } else if (knownStartPeak != null) {
    peakEquity = knownStartPeak;
  } else {
    const denom = 1 + Math.min(maxDrawdownPct, amountPct) / 100;
    peakEquity = denom > 0 ? troughEquity / denom : runningPeak;
  }
  let recoveryIdx: number | null = null;
  for (let index = troughIdx + 1; index < ordered.length; index += 1) {
    const equity = finite(ordered[index].total_equity) as number;
    if (equity >= peakEquity - 1e-9 || perRowDd[index] >= -1e-9) {
      recoveryIdx = index;
      break;
    }
  }
  const lastDate = ordered[lastIdx].trade_date;
  const recovered = recoveryIdx != null;
  return {
    hasData: true,
    hasDrawdown: true,
    amountPct,
    peakDate,
    peakEquity,
    troughDate: ordered[troughIdx].trade_date,
    troughEquity,
    recoveryDate: recovered ? ordered[recoveryIdx!].trade_date : null,
    recovered,
    endDate: recovered ? ordered[recoveryIdx!].trade_date : lastDate,
    durationPeakToTroughDays: peakKnown ? troughIdx - peakIdx : null,
    durationToRecoveryDays: peakKnown
      ? (recovered ? recoveryIdx! : lastIdx) - peakIdx
      : null,
    peakDateUnknown,
    ongoing: !recovered,
  };
}

export interface BenchmarkComparison {
  available: boolean;
  reason:
    | "missing_data"
    | "missing_first"
    | "missing_last"
    | "invalid"
    | null;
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

export function computeBenchmarkComparison(
  snapshots: AccountSnapshot[],
  benchmark: AccountBenchmarkPoint[]
): BenchmarkComparison {
  const ordered = snapshots
    .filter((row) => row && row.trade_date)
    .slice()
    .sort((a, b) => a.trade_date.localeCompare(b.trade_date));
  const baseDisclosure =
    "基准曲线在指数缺日时可能沿用前一有效收盘；相对收益按双方首末同日收盘收益率相减（百分点）。";
  if (ordered.length < 2) {
    return {
      available: false,
      reason: "missing_data",
      firstDate: ordered[0]?.trade_date ?? null,
      lastDate: ordered[ordered.length - 1]?.trade_date ?? null,
      accountReturnPct: null,
      benchmarkReturnPct: null,
      diffPctPoints: null,
      startClose: null,
      endClose: null,
      forwardFillSuspected: false,
      disclosure: baseDisclosure,
    };
  }
  const first = ordered[0];
  const last = ordered[ordered.length - 1];
  const byDate = new Map<string, AccountBenchmarkPoint>();
  for (const row of benchmark || []) {
    if (row && row.trade_date) byDate.set(row.trade_date, row);
  }
  const startPoint = byDate.get(first.trade_date);
  const endPoint = byDate.get(last.trade_date);
  const missingFirst = !startPoint;
  const missingLast = !endPoint;
  let forwardFillSuspected = false;
  if (!missingFirst) {
    for (const row of ordered) {
      if (row.trade_date < first.trade_date) continue;
      if (!byDate.has(row.trade_date)) {
        forwardFillSuspected = true;
        break;
      }
    }
  }
  const invalid = (() => {
    const firstEq = finite(first.total_equity);
    const lastEq = finite(last.total_equity);
    const startClose = finite(startPoint?.close);
    const endClose = finite(endPoint?.close);
    return {
      firstEq,
      lastEq,
      startClose,
      endClose,
      bad:
        firstEq == null ||
        lastEq == null ||
        firstEq <= 0 ||
        startClose == null ||
        endClose == null ||
        startClose <= 0 ||
        endClose <= 0,
    };
  })();
  const accountReturnPct =
    invalid.firstEq != null && invalid.lastEq != null && invalid.firstEq > 0
      ? (invalid.lastEq / invalid.firstEq - 1) * 100
      : null;
  const benchmarkReturnPct =
    !missingFirst && !missingLast && invalid.startClose != null && invalid.endClose != null && invalid.startClose > 0
      ? (invalid.endClose / invalid.startClose - 1) * 100
      : null;
  const available =
    !missingFirst && !missingLast && !invalid.bad && accountReturnPct != null && benchmarkReturnPct != null;
  return {
    available,
    reason: missingFirst
      ? "missing_first"
      : missingLast
        ? "missing_last"
        : invalid.bad
          ? "invalid"
          : null,
    firstDate: first.trade_date,
    lastDate: last.trade_date,
    accountReturnPct,
    benchmarkReturnPct,
    diffPctPoints:
      available && accountReturnPct != null && benchmarkReturnPct != null
        ? accountReturnPct - benchmarkReturnPct
        : null,
    startClose: invalid.startClose,
    endClose: invalid.endClose,
    forwardFillSuspected,
    disclosure: forwardFillSuspected
      ? `${baseDisclosure} 当前基准序列缺少部分快照日，已检测到可能沿用前收。`
      : baseDisclosure,
  };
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

/**
 * 把后端基准权益（从期初现金/基准起点起算）按账户首个快照收盘日重新归一：
 * 归一后基准首点权益 = 账户首日权益，图/数据表/tooltip 与相对收益差同源。
 * 首末缺指数或收盘无效时不输出同起点曲线，绝不冒充同起点。
 */
export function buildSameStartBenchmark(
  snapshots: AccountSnapshot[],
  benchmark: AccountBenchmarkPoint[]
): SameStartBenchmark {
  const ordered = (snapshots || [])
    .filter((row) => row && row.trade_date)
    .slice()
    .sort((a, b) => a.trade_date.localeCompare(b.trade_date));
  const baseDisclosure =
    "基准按账户首日收盘归一，比较起点为双方首个共同交易日；原批次累计收益仍按期初资金起算。";
  if (!ordered.length || !(benchmark || []).length) {
    return {
      available: false,
      reason: "missing_data",
      firstDate: ordered[0]?.trade_date ?? null,
      lastDate: ordered[ordered.length - 1]?.trade_date ?? null,
      firstEquity: null,
      firstClose: null,
      lastClose: null,
      points: [],
      forwardFillSuspected: false,
      disclosure: baseDisclosure,
    };
  }
  const first = ordered[0];
  const last = ordered[ordered.length - 1];
  const firstEquity = finite(first.total_equity);
  const byDate = new Map<string, AccountBenchmarkPoint>();
  for (const row of benchmark || []) {
    if (row && row.trade_date) byDate.set(row.trade_date, row);
  }
  const firstPoint = byDate.get(first.trade_date);
  const lastPoint = byDate.get(last.trade_date);
  const firstClose = finite(firstPoint?.close);
  const lastClose = finite(lastPoint?.close);
  const invalidEquity = firstEquity == null || firstEquity <= 0;
  const invalidFirst = firstClose == null || firstClose <= 0;
  const invalidLast = lastClose == null || lastClose <= 0;
  const reason = invalidEquity
    ? "invalid"
    : invalidFirst
      ? "missing_first"
      : invalidLast
        ? "missing_last"
        : null;
  if (reason) {
    return {
      available: false,
      reason,
      firstDate: first.trade_date,
      lastDate: last.trade_date,
      firstEquity,
      firstClose,
      lastClose,
      points: [],
      forwardFillSuspected: false,
      disclosure:
        reason === "missing_first"
          ? "缺首日指数收盘，不同起点基准不绘制，也不冒充同起点比较。"
          : reason === "missing_last"
            ? "缺末日指数收盘，同起点基准不完整，不绘制也不展示全段差值。"
            : "首日账户权益或指数收盘无效，不展示同起点基准。",
    };
  }
  let forwardFillSuspected = false;
  const points: AccountBenchmarkPoint[] = [];
  for (const row of ordered) {
    const point = byDate.get(row.trade_date);
    if (!point) {
      forwardFillSuspected = true;
      continue;
    }
    const close = finite(point.close);
    if (close == null || close <= 0) {
      forwardFillSuspected = true;
      continue;
    }
    points.push({
      ...point,
      close,
      total_equity: (firstEquity as number) * (close / (firstClose as number)),
      cumulative_return: (close / (firstClose as number) - 1) * 100,
    });
  }
  return {
    available: true,
    reason: null,
    firstDate: first.trade_date,
    lastDate: last.trade_date,
    firstEquity,
    firstClose,
    lastClose,
    points,
    forwardFillSuspected,
    disclosure: forwardFillSuspected
      ? `${baseDisclosure} 指数序列缺日，可能沿用前一有效收盘。`
      : baseDisclosure,
  };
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

export const BUY_REASON_LABELS: Record<string, string> = {
  buy_open_ma5_pullback: "开盘回踩MA5",
  buy_open_turn_strong: "弱转强",
  buy_divergence_first_break: "分歧买龙",
  buy_dragon_comeback: "龙回头",
};

export const SELL_REASON_LABELS: Record<string, string> = {
  first_day_stop_half: "首日止损减半",
  first_day_disaster_stop: "首日灾难止损",
  first_day_stop_loss: "硬止损",
  hard_stop_loss: "硬止损",
  trailing_take_profit: "移动止盈",
  profit_back_to_cost_take_profit: "回本止盈",
  high_open_7pct_no_limit_5m_clear: "高开7%未涨停5分清仓",
  high_open_5pct_no_limit_30m_clear: "高开5%未涨停30分清仓",
  soft_time_stop: "软时间止损",
  next_day_close_below_open: "次日收盘低于开盘",
  close_below_open_stop: "收盘低于开盘止损",
  break_intraday_ma_stop: "跌破日内均线",
  hard_time_stop: "硬时间止损",
  next_day_limit_up_half: "次日涨停减半",
  volume_spike_take_profit: "放量止盈",
};

function reasonGroupLabel(dimension: GroupDimension, raw: string): string {
  if (dimension === "buy") return BUY_REASON_LABELS[raw] ?? raw;
  if (dimension === "sell") return SELL_REASON_LABELS[raw] ?? raw;
  if (dimension === "stock") return raw;
  return raw;
}

export function positionGroupKey(
  position: AccountPosition,
  dimension: GroupDimension
): string {
  if (dimension === "buy") return position.entry_reason_code || "未知买点";
  if (dimension === "sell") return position.exit_reason_code || "未知卖点";
  if (dimension === "hold") return String(position.hold_days ?? "未知");
  return `${position.code} ${position.name}`.trim() || "未知股票";
}

export function buildPositionGroups(
  positions: AccountPosition[],
  dimension: GroupDimension,
  minSample = 5
): DiagnosticGroupRow[] {
  const closed = (positions || []).filter(
    (row) => (row.status || "closed") === "closed"
  );
  const buckets = new Map<string, AccountPosition[]>();
  for (const position of closed) {
    const key = positionGroupKey(position, dimension);
    const list = buckets.get(key) ?? [];
    list.push(position);
    buckets.set(key, list);
  }
  const rows: DiagnosticGroupRow[] = [];
  for (const [key, items] of buckets.entries()) {
    const returns = items
      .map((item) => finite(item.realized_return))
      .filter((value): value is number => value != null);
    // 生命周期分组只使用已实现 realized_pnl；缺失不回填 period_pnl，也不混算。
    const pnlEntries = items
      .map((item) => finite(item.realized_pnl))
      .filter((value): value is number => value != null);
    const wins = returns.filter((value) => value > 0).length;
    const losses = returns.filter((value) => value < 0).length;
    const flats = returns.length - wins - losses;
    const netPnlAmount = pnlEntries.length
      ? pnlEntries.reduce((sum, value) => sum + value, 0)
      : null;
    const amountCoverage: DiagnosticGroupRow["amountCoverage"] = !pnlEntries.length
      ? "none"
      : pnlEntries.length < items.length
        ? "partial"
        : "realized_pnl";
    const profit = pnlEntries.reduce((sum, value) => sum + Math.max(0, value), 0);
    const loss = -pnlEntries.reduce((sum, value) => sum + Math.min(0, value), 0);
    const flags: string[] = [];
    if (items.length < minSample) flags.push("小样本");
    // 全零/全平局既不是全赢也不是全亏；只有全部样本同号才给标签。
    if (returns.length > 0 && wins === returns.length) flags.push("全赢");
    if (returns.length > 0 && losses === returns.length) flags.push("全亏");
    if (pnlEntries.length < items.length) flags.push("金额覆盖不足");
    let label = reasonGroupLabel(dimension, key);
    if (dimension === "hold") label = `${key} 天`;
    rows.push({
      dimension,
      key,
      label,
      count: items.length,
      wins,
      losses,
      flats,
      winRatePct: returns.length ? (wins / returns.length) * 100 : null,
      avgReturnPct: mean(returns),
      netPnlAmount,
      avgPnlAmount: netPnlAmount != null ? netPnlAmount / pnlEntries.length : null,
      amountKnown: pnlEntries.length,
      amountCoverage,
      profitLossRatio: loss > 0 ? profit / loss : null,
      smallSample: items.length < minSample,
      flags,
    });
  }
  rows.sort((a, b) => b.count - a.count || a.key.localeCompare(b.key));
  return rows;
}

export type ContributionPrecision = "precise" | "approximate" | "unknown" | "unavailable";

export interface ContributionHighlights {
  precision: ContributionPrecision;
  note: string;
  topPositive: EntryContribution | null;
  topNegative: EntryContribution | null;
  concentrationPct: number | null;
  concentrationLabel: string | null;
  reconcilable: boolean;
}

export interface EntryContribution {
  reasonCode: string;
  label: string;
  periodPnl: number;
  trades: number;
  hasOpen: boolean;
}

/** 生产入口返回 precise，summary 返回 period_pnl；两者同义，均统一识别。 */
export function normalizeContributionBasis(
  basis: unknown
): "precise" | "legacy" | "unknown" | "unavailable" {
  if (basis === "precise" || basis === "period_pnl") return "precise";
  if (basis === "legacy_approximation") return "legacy";
  if (basis === "unknown") return "unknown";
  return "unavailable";
}

/**
 * 后端 entry_reason_stats 会预生成全部 BUY_SIGNAL_CODES 行；无交易且无本段
 * 持仓的占位组固定为 trades=0 / period_codes=0 / has_open=false / 金额为 null。
 * 仅当接口真实字段能证实是这类空占位行时才排除，绝不用缺省值替它填 0。
 */
function isEmptyContributionPlaceholder(row: {
  trades?: number;
  period_codes?: number | null;
  period_pnl?: number | null;
  contribution?: number | null;
  realized_part?: number | null;
  unrealized_part?: number | null;
  has_open?: boolean;
}): boolean {
  if (Number(row.trades ?? 0) > 0) return false;
  if (row.has_open === true) return false;
  if (row.period_codes !== 0) return false;
  if (row.period_pnl != null || row.contribution != null) return false;
  if (row.realized_part != null || row.unrealized_part != null) return false;
  return true;
}

export function getContributionHighlights(
  stats: AccountPositionStats | null
): ContributionHighlights {
  if (!stats) {
    return {
      precision: "unavailable",
      note: "未提供本段归因统计",
      topPositive: null,
      topNegative: null,
      concentrationPct: null,
      concentrationLabel: null,
      reconcilable: false,
    };
  }
  const basis = normalizeContributionBasis(stats.contribution_basis);
  const labelFor = (code: string, fallback: string) =>
    BUY_REASON_LABELS[code] ?? (fallback && fallback !== code ? fallback : code);
  if (basis === "unknown") {
    return {
      precision: "unknown",
      note: "未知（旧数据缺期初估值/盯市价），不输出归因排名",
      topPositive: null,
      topNegative: null,
      concentrationPct: null,
      concentrationLabel: null,
      reconcilable: false,
    };
  }
  if (basis === "unavailable") {
    return {
      precision: "unavailable",
      note: "未提供本段归因口径（not_provided），不输出精确排名",
      topPositive: null,
      topNegative: null,
      concentrationPct: null,
      concentrationLabel: null,
      reconcilable: false,
    };
  }
  const allRows = (stats.rows || []).filter(
    (row) => row.reason_code !== "__total__"
  );
  const reconcile = stats.reconciliation;
  const activeRows = allRows.filter(
    (row) => !isEmptyContributionPlaceholder(row)
  );
  const integrityFailure =
    stats.period_complete === false ||
    (stats.unknown_rows ?? 0) > 0 ||
    reconcile?.within_tolerance === false;
  if (!activeRows.length && !integrityFailure) {
    return {
      precision: basis === "legacy" ? "approximate" : "unavailable",
      note: "暂无本段贡献（无已发生交易或本段持仓的分组）",
      topPositive: null,
      topNegative: null,
      concentrationPct: null,
      concentrationLabel: null,
      reconcilable: false,
    };
  }
  const missingAmounts = activeRows.some(
    (row) => finite(row.period_pnl) == null
  );
  const reconcileOk = Boolean(
    reconcile?.within_tolerance === true &&
      (stats.unknown_rows ?? 0) === 0 &&
      stats.period_complete !== false &&
      !missingAmounts
  );
  if (basis === "precise" && !reconcileOk) {
    const reasons: string[] = [];
    if (reconcile?.diff != null) {
      reasons.push(`权益对账差 ${Math.abs(reconcile.diff).toFixed(2)}`);
    }
    if (stats.period_complete === false) reasons.push("期间归因不完整");
    if ((stats.unknown_rows ?? 0) > 0) reasons.push(`unknown ${stats.unknown_rows} 行`);
    if (missingAmounts) reasons.push("存在缺少期间金额的分组");
    return {
      precision: "unavailable",
      note: `${reasons.length ? reasons.join("；") : "对账未通过"}，不输出精确归因排名`,
      topPositive: null,
      topNegative: null,
      concentrationPct: null,
      concentrationLabel: null,
      reconcilable: false,
    };
  }
  const rows = activeRows.filter((row) => finite(row.period_pnl) != null);
  const entries: EntryContribution[] = rows.map((row) => ({
    reasonCode: row.reason_code,
    label: labelFor(row.reason_code, row.label),
    periodPnl: Number(row.period_pnl),
    trades: row.trades,
    hasOpen: Boolean(row.has_open),
  }));
  if (!entries.length) {
    return {
      precision: basis === "legacy" ? "approximate" : "unavailable",
      note: "暂无本段金额分组",
      topPositive: null,
      topNegative: null,
      concentrationPct: null,
      concentrationLabel: null,
      reconcilable: false,
    };
  }
  const sorted = entries.slice().sort((a, b) => b.periodPnl - a.periodPnl);
  const topPositive = sorted[0].periodPnl > 0 ? sorted[0] : null;
  const negative = entries
    .filter((entry) => entry.periodPnl < 0)
    .sort((a, b) => a.periodPnl - b.periodPnl)[0];
  const positiveSum = entries.reduce(
    (sum, entry) => sum + Math.max(0, entry.periodPnl),
    0
  );
  const precision: ContributionPrecision =
    basis === "legacy" ? "approximate" : "precise";
  const concentrationPct =
    topPositive && positiveSum > 0
      ? (topPositive.periodPnl / positiveSum) * 100
      : null;
  return {
    precision,
    note:
      precision === "precise"
        ? "精确口径（期初盯市 + 本段账本）"
        : "旧数据近似（不可冒充精确归因）",
    topPositive,
    topNegative: negative ?? null,
    concentrationPct,
    concentrationLabel: topPositive?.label ?? null,
    reconcilable: precision === "precise" ? reconcileOk : false,
  };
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
  }>;
  warnings: string[];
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
}

function strategyRefOf(run: AccountRun | null): Record<string, unknown> | null {
  const meta = run?.run_meta;
  const ref = meta?.strategy_ref;
  if (!ref || typeof ref !== "object" || Array.isArray(ref)) return null;
  return ref as Record<string, unknown>;
}

function frozenIdentityOf(run: AccountRun | null): string | null {
  const ref = strategyRefOf(run);
  if (!ref) return null;
  const picked: Record<string, unknown> = {};
  for (const key of (
    [
      "strategy_id",
      "snapshot_id",
      "params_hash",
      "toolkit_version",
      "sdk_version",
      "schema_version",
    ] as const
  )) {
    if (ref[key] != null && ref[key] !== "") picked[key] = ref[key];
  }
  return Object.keys(picked).length ? canonicalJson(picked) : null;
}

function strategyVersionOf(run: AccountRun | null): string | null {
  const ref = strategyRefOf(run);
  if (!ref) return null;
  const parts: string[] = [];
  if (typeof ref.strategy_id === "string" && ref.strategy_id) {
    const raw = ref.strategy_id;
    const label = raw.startsWith("user:")
      ? `用户策略 ${raw.slice(5)}`
      : raw.startsWith("builtin:")
        ? `内建策略 ${raw.slice(8)}`
        : raw;
    parts.push(`策略 ${label}`);
  }
  if (typeof ref.snapshot_id === "string" && ref.snapshot_id) {
    parts.push(`快照 ${ref.snapshot_id}`);
  }
  if (typeof ref.params_hash === "string" && ref.params_hash) {
    parts.push(`参数指纹 ${ref.params_hash}`);
  }
  if (typeof ref.toolkit_version === "string" && ref.toolkit_version) {
    parts.push(`工具链 ${ref.toolkit_version}`);
  }
  if (ref.sdk_version != null && ref.sdk_version !== "") {
    parts.push(`SDK ${String(ref.sdk_version)}`);
  }
  return parts.length ? parts.join(" · ") : null;
}

function startPositionsOf(run: AccountRun | null): {
  known: boolean;
  canonical: string | null;
  count: number | null;
  label: string;
} {
  if (!run) return { known: false, canonical: null, count: null, label: "未知" };
  if (run.start_state_recorded === false) {
    return { known: false, canonical: null, count: null, label: "未知（旧批次未记录）" };
  }
  if (!Array.isArray(run.start_positions)) {
    return { known: false, canonical: null, count: null, label: "未知" };
  }
  const positions = run.start_positions.map((position) => ({
    code: position.code,
    qty: position.qty,
    cost: position.cost,
    entry_date: position.entry_date,
    entry_price: position.entry_price,
  }));
  return {
    known: true,
    canonical: canonicalJson(positions),
    count: positions.length,
    label: positions.length ? `继承仓 ${positions.length} 笔` : "空仓起点",
  };
}

const FEE_ASSUMPTION_KEYS = [
  "buy_slippage",
  "sell_slippage",
  "commission_rate",
  "stamp_tax_rate",
  "min_commission",
  "transfer_fee_rate",
  "fee_bps",
  "fee_assumption",
];

function feeAssumptionOf(run: AccountRun | null): string | null {
  if (!run) return null;
  const picked: Record<string, unknown> = {};
  const meta = run.run_meta || {};
  const ref = strategyRefOf(run);
  const containers: Array<Record<string, unknown>> = [
    run.strategy_params || {},
    meta,
    ref || {},
    (ref?.params as Record<string, unknown>) || {},
  ];
  for (const container of containers) {
    if (!container || typeof container !== "object") continue;
    for (const key of Object.keys(container)) {
      if (FEE_ASSUMPTION_KEYS.includes(key)) {
        picked[key] = container[key];
      } else if (/fee|slippage|commission|stamp/i.test(key)) {
        picked[key] = container[key];
      }
    }
  }
  if (meta.fee_assumption && typeof meta.fee_assumption === "object") {
    picked.fee_assumption = meta.fee_assumption;
  }
  return Object.keys(picked).length ? canonicalJson(picked) : null;
}

function snapshotDatesOf(snapshots: AccountSnapshot[]): string[] {
  return (snapshots || [])
    .map((row) => row?.trade_date)
    .filter((date): date is string => typeof date === "string" && Boolean(date))
    .sort();
}

function metaString(run: AccountRun | null, keys: string[]): string | null {
  if (!run) return null;
  for (const key of keys) {
    const direct = (run as unknown as Record<string, unknown>)[key];
    if (direct != null && direct !== "") return typeof direct === "object" ? JSON.stringify(direct) : String(direct);
    const meta = run.run_meta || {};
    const value = meta[key];
    if (value != null && value !== "") {
      return typeof value === "object" ? JSON.stringify(value) : String(value);
    }
  }
  return null;
}

function canonicalJson(value: unknown): string {
  if (value == null) return "null";
  if (typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  const obj = value as Record<string, unknown>;
  return `{${Object.keys(obj)
    .sort()
    .map((key) => `${JSON.stringify(key)}:${canonicalJson(obj[key])}`)
    .join(",")}}`;
}

function paramDiffKeysOf(
  left: Record<string, unknown>,
  right: Record<string, unknown>
): string[] {
  const keys = new Set([...Object.keys(left || {}), ...Object.keys(right || {})]);
  return Array.from(keys)
    .filter((key) => canonicalJson(left?.[key]) !== canonicalJson(right?.[key]))
    .sort();
}

export function compareAccountRuns(
  currentRun: AccountRun | null,
  currentSummary: AccountSummary | null,
  currentSnapshots: AccountSnapshot[],
  otherRun: AccountRun | null,
  otherSummary: AccountSummary | null,
  otherSnapshots: AccountSnapshot[]
): RunComparison {
  const side = (
    run: AccountRun | null,
    summary: AccountSummary | null,
    snapshots: AccountSnapshot[]
  ): ComparisonSide => {
    const startState = startPositionsOf(run);
    const dates = snapshotDatesOf(snapshots);
    return {
      runId: run?.id ?? null,
      label: run?.display_name || run?.strategy_name || "—",
      dateFrom: run?.date_from ?? null,
      dateTo: run?.date_to ?? null,
      startEquity:
        finite(summary?.start_equity) ??
        finite(run?.start_equity) ??
        finite(run?.base_equity) ??
        finite(run?.initial_cash),
      initialCash: finite(run?.initial_cash),
      totalReturn: finite(summary?.total_return ?? run?.total_return),
      maxDrawdown: finite(summary?.max_drawdown ?? run?.max_drawdown),
      sharpe: finite(summary?.sharpe),
      fees: finite(summary?.fees),
      closedCount: finite(summary?.closed_count),
      dataQuality: metaString(run, ["data_quality"]),
      runType: run?.base_run_id ? "增量续算" : "全量回测",
      baseRunId: run?.base_run_id ?? null,
      version: strategyVersionOf(run),
      frozenIdentity: frozenIdentityOf(run),
      params: (run?.strategy_params || {}) as Record<string, unknown>,
      snapshotDays: snapshots.length,
      snapshotDates: dates,
      startPositionsKnown: startState.known,
      startPositions: startState.canonical,
      startPositionsCount: startState.count,
      startStateLabel: startState.label,
      feeAssumption: feeAssumptionOf(run),
    };
  };
  const left = side(currentRun, currentSummary, currentSnapshots);
  const right = side(otherRun, otherSummary, otherSnapshots);
  const reasons: string[] = [];
  if (!currentRun || !otherRun) reasons.push("缺少可比较的回测批次");
  if (left.dateFrom !== right.dateFrom || left.dateTo !== right.dateTo) {
    reasons.push("回测区间不同");
  }
  if (left.runType !== right.runType) reasons.push("回测类型不同（全量/增量）");
  if (!left.snapshotDates.length || !right.snapshotDates.length) {
    reasons.push("快照日期覆盖未知");
  } else if (canonicalJson(left.snapshotDates) !== canonicalJson(right.snapshotDates)) {
    reasons.push(
      `快照日期覆盖不同（${left.snapshotDates.length} 日 / ${right.snapshotDates.length} 日）`
    );
  }
  if (!left.startPositionsKnown || !right.startPositionsKnown) {
    reasons.push("期初状态（继承仓）未知");
  } else if (left.startPositions !== right.startPositions) {
    reasons.push("期初持仓状态（继承仓）不同");
  }
  if (
    left.startEquity != null &&
    right.startEquity != null &&
    Math.abs(left.startEquity - right.startEquity) > 0.01
  ) {
    reasons.push("本段起点权益不同");
  } else if (left.startEquity == null || right.startEquity == null) {
    reasons.push("起点权益未知");
  }
  if (!left.dataQuality || !right.dataQuality) {
    reasons.push("行情质量未知");
  } else if (left.dataQuality !== right.dataQuality) {
    const qualityLabel = (raw: string) => {
      const labels: Record<string, string> = {
        strict_5min: "严格 5 分钟",
        strict_1min: "严格 1 分钟",
        strict_15min: "严格 15 分钟",
        strict_day: "严格日线",
        mixed: "混合",
        fallback: "降级回退",
        degraded: "降级",
        unknown: "未知",
      };
      return labels[raw] ?? raw;
    };
    reasons.push(
      `行情质量不同（${qualityLabel(left.dataQuality)} / ${qualityLabel(right.dataQuality)}）`
    );
  }
  if (!left.version || !right.version) {
    reasons.push("冻结策略身份/版本未知（缺 run_meta.strategy_ref）");
  } else {
    const leftRef = strategyRefOf(currentRun) || {};
    const rightRef = strategyRefOf(otherRun) || {};
    const methodKeys = ["toolkit_version", "sdk_version", "schema_version"];
    const methodDiff = methodKeys.some(
      (key) => canonicalJson(leftRef[key] ?? null) !== canonicalJson(rightRef[key] ?? null)
    );
    if (methodDiff) {
      reasons.push("冻结策略工具链/SDK 版本不同");
    }
  }
  if (left.feeAssumption || right.feeAssumption) {
    if (!left.feeAssumption || !right.feeAssumption) {
      reasons.push("费用假设未完整提供");
    } else if (left.feeAssumption !== right.feeAssumption) {
      reasons.push("费用假设不同");
    }
  }
  const paramDiffKeys = paramDiffKeysOf(left.params, right.params);
  const comparable = reasons.length === 0;
  const formatPctValue = (value: number | null) =>
    value == null ? "未提供" : `${value.toFixed(2)}%`;
  const formatAmount = (value: number | null) =>
    value == null ? "未提供" : `¥${value.toFixed(2)}`;
  const differences: RunComparison["differences"] = [
    {
      field: "累计收益",
      current: formatPctValue(left.totalReturn),
      other: formatPctValue(right.totalReturn),
      difference:
        comparable && left.totalReturn != null && right.totalReturn != null
          ? `${(left.totalReturn - right.totalReturn).toFixed(2)} 个百分点`
          : null,
    },
    {
      field: "最大回撤",
      current: formatPctValue(left.maxDrawdown),
      other: formatPctValue(right.maxDrawdown),
      difference:
        comparable && left.maxDrawdown != null && right.maxDrawdown != null
          ? `${(left.maxDrawdown - right.maxDrawdown).toFixed(2)} 个百分点`
          : null,
    },
    {
      field: "年化夏普",
      current: left.sharpe != null ? left.sharpe.toFixed(2) : "不可算",
      other: right.sharpe != null ? right.sharpe.toFixed(2) : "不可算",
      difference:
        comparable && left.sharpe != null && right.sharpe != null
          ? (left.sharpe - right.sharpe).toFixed(2)
          : null,
    },
    {
      field: "费用",
      current: formatAmount(left.fees),
      other: formatAmount(right.fees),
      difference:
        comparable && left.fees != null && right.fees != null
          ? `¥${(left.fees - right.fees).toFixed(2)}`
          : null,
    },
  ];
  const warnings = [
    "历史批次对比只描述差异，不能证明参数变化造成收益变化。",
  ];
  if (left.frozenIdentity !== right.frozenIdentity) {
    warnings.push("冻结策略身份/版本不同：仅描述差异，不能证明参数变化造成收益变化。");
  }
  if (!comparable) warnings.push("仅并列展示，条件未知或不同处不计算差值。");
  if (paramDiffKeys.length) {
    warnings.push(`参数差异键：${paramDiffKeys.join("、")}`);
  } else {
    warnings.push("参数键值一致（仍需核对版本与冻结输入）。");
  }
  return {
    comparable,
    reasons,
    current: left,
    other: right,
    differences,
    warnings,
  };
}

export interface PositionTradeMatch {
  trades: AccountTrade[];
  ambiguous: boolean;
  reason: string | null;
  matchedPositions: number;
}

/**
 * 按对应持仓期间配对交割：同代码 + 买入日/区间内卖出，重复开仓/串批不会混入。
 * 任一持仓缺可配对买卖、或同一笔交割可归属多个持仓批次时返回 ambiguous，
 * 调用方应只展示原始持仓，不猜测配对。
 */
export function matchTradesToPositions(
  positions: AccountPosition[],
  trades: AccountTrade[]
): PositionTradeMatch {
  const closed = (positions || []).filter(
    (row) => (row.status || "closed") === "closed"
  );
  if (!closed.length) {
    return { trades: [], ambiguous: false, reason: null, matchedPositions: 0 };
  }
  const tradeList = trades || [];
  const assignment = new Map<number, number[]>();
  let ambiguousReason: string | null = null;
  for (let pIndex = 0; pIndex < closed.length; pIndex += 1) {
    const position = closed[pIndex];
    const entryDate = position.entry_date;
    const exitDate = position.exit_date;
    if (!entryDate || !exitDate || entryDate > exitDate) {
      ambiguousReason = ambiguousReason ?? "持仓期间不完整，无法配对交割";
      continue;
    }
    const buys: number[] = [];
    const sells: number[] = [];
    for (let tIndex = 0; tIndex < tradeList.length; tIndex += 1) {
      const trade = tradeList[tIndex];
      if (!trade || trade.code !== position.code) continue;
      if (trade.side === "BUY" && trade.trade_date === entryDate) {
        buys.push(tIndex);
      } else if (
        trade.side === "SELL" &&
        trade.trade_date >= entryDate &&
        trade.trade_date <= exitDate
      ) {
        sells.push(tIndex);
      }
    }
    if (!buys.length || !sells.length) {
      ambiguousReason = ambiguousReason ?? "所选持仓缺少可配对的买入/卖出交割";
    }
    for (const index of [...buys, ...sells]) {
      const owners = assignment.get(index) ?? [];
      owners.push(pIndex);
      assignment.set(index, owners);
    }
  }
  if (ambiguousReason) {
    return {
      trades: [],
      ambiguous: true,
      reason: ambiguousReason,
      matchedPositions: closed.length,
    };
  }
  // 同日换仓：旧持仓在当日卖出、新持仓在当日买入；卖出只归 exit_date=当日
  // 的持仓，不归当日新开仓；买入同理只归 entry_date=当日。
  const finalOwners = new Map<number, number[]>();
  for (const [tIndex, owners] of assignment.entries()) {
    const trade = tradeList[tIndex];
    let filtered = owners;
    if (owners.length > 1) {
      if (trade.side === "SELL") {
        const exiting = owners.filter(
          (pIndex) => closed[pIndex].exit_date === trade.trade_date
        );
        if (exiting.length === 1) filtered = exiting;
      } else if (trade.side === "BUY") {
        const entering = owners.filter(
          (pIndex) => closed[pIndex].entry_date === trade.trade_date
        );
        if (entering.length === 1) filtered = entering;
      }
    }
    if (filtered.length !== 1) {
      return {
        trades: [],
        ambiguous: true,
        reason: "同一笔交割可归属多个持仓批次，无法可靠归属",
        matchedPositions: closed.length,
      };
    }
    finalOwners.set(tIndex, filtered);
  }
  const matched = Array.from(finalOwners.keys())
    .map((index) => tradeList[index])
    .sort((a, b) =>
      a.trade_date === b.trade_date
        ? a.code === b.code
          ? a.side.localeCompare(b.side)
          : a.code.localeCompare(b.code)
        : a.trade_date.localeCompare(b.trade_date)
    );
  return {
    trades: matched,
    ambiguous: false,
    reason: null,
    matchedPositions: closed.length,
  };
}

export function filterTrades(
  trades: AccountTrade[],
  filters: {
    dateFrom?: string;
    dateTo?: string;
    code?: string;
    side?: string;
    reason?: string;
  }
): AccountTrade[] {
  return (trades || []).filter((row) => {
    if (filters.dateFrom && row.trade_date < filters.dateFrom) return false;
    if (filters.dateTo && row.trade_date > filters.dateTo) return false;
    if (filters.code && row.code !== filters.code) return false;
    if (filters.side && row.side !== filters.side) return false;
    if (filters.reason && row.reason_code !== filters.reason) return false;
    return true;
  });
}

export function filterPositions(
  positions: AccountPosition[],
  filters: {
    dateFrom?: string;
    dateTo?: string;
    code?: string;
    side?: string;
    reason?: string;
    buyReason?: string;
    sellReason?: string;
  }
): AccountPosition[] {
  return (positions || []).filter((row) => {
    if (filters.dateFrom && row.exit_date && row.exit_date < filters.dateFrom) return false;
    if (filters.dateTo && row.entry_date && row.entry_date > filters.dateTo) return false;
    if (filters.code && row.code !== filters.code) return false;
    if (filters.buyReason && row.entry_reason_code !== filters.buyReason) return false;
    if (filters.sellReason && row.exit_reason_code !== filters.sellReason) return false;
    if (filters.reason && row.entry_reason_code !== filters.reason && row.exit_reason_code !== filters.reason) {
      return false;
    }
    return true;
  });
}

export function filterEvents(
  events: AccountTimelineEvent[],
  filters: { dateFrom?: string; dateTo?: string; code?: string }
): AccountTimelineEvent[] {
  return (events || []).filter((row) => {
    if (filters.dateFrom && row.event_date < filters.dateFrom) return false;
    if (filters.dateTo && row.event_date > filters.dateTo) return false;
    if (filters.code && row.code !== filters.code) return false;
    return true;
  });
}
