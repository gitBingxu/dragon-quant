// 选股诊断 / 入榜趋势的纯计算（零 React 依赖）。
// 口径来源：
// - scan-quality: research/scan_quality.py，收益字段已是百分数，胜率是 0–1 比率；
// - dragons summary: summarize_review_rows，严格 / 宽松各有独立成熟分母。

import type { Dragon, ReviewCaliber } from "../api/dragons";
import type { ScanQuality, ScanQualityGroup } from "../api/research";

export type Horizon = 1 | 3 | 5;

function finite(value: unknown): number | null {
  if (value == null || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function horizonOptions(_data: ScanQuality | null): Horizon[] {
  // 后端固定评估 1/3/5 日；即使某个窗口缺样本也必须保留切换入口，
  // 不能把「3 日暂无有效样本」误判成只有其它窗口可选。
  return [1, 3, 5];
}

export function primaryHorizon(_data: ScanQuality | null): Horizon {
  return 3;
}

export interface HorizonGroupMetrics {
  key: string;
  label: string;
  samples: number;
  valid: number;
  stocks: number;
  days: number;
  meanNetReturnPct: number | null;
  winRatePct: number | null;
  diffVsBaselinePct: number | null;
  avgMaxOpportunityPct: number | null;
  missedOpportunityPct: number | null;
  group: ScanQualityGroup | null;
}

export interface HorizonDimensionView {
  key: string;
  title: string;
  description: string;
  rows: HorizonGroupMetrics[];
}

export interface HorizonView {
  horizon: Horizon;
  primary: Horizon;
  isPrimary: boolean;
  horizonHasData: boolean;
  baseline: HorizonGroupMetrics;
  passed: HorizonGroupMetrics | null;
  rejected: HorizonGroupMetrics | null;
  dimensions: HorizonDimensionView[];
  coverage: {
    daysWithScan: number;
    rawContributions: number;
    canonicalCandidates: number;
    duplicateContributions: number;
    matureSamples: number;
    horizonValid: number;
    horizonImmature: number;
    horizonMissingExitBar: number;
    excludedImmature: number;
    excludedEntryInvalid: number;
    excludedOneWord: number;
  };
  coverageGap: string | null;
  mainWindowExtra: {
    label: string;
    baselineMedian: number | null;
    baselineDateEqual: number | null;
    baselineMissedOpportunity: number | null;
    spreadValue: number | null;
    spreadLow: number | null;
    spreadHigh: number | null;
    spreadStatus: string | null;
  } | null;
}

const DIMENSION_DEFS: Array<{
  key: string;
  title: string;
  description: string;
  groupKey: string;
  labels: Record<string, string>;
}> = [
  {
    key: "gate",
    title: "通过 / 否决",
    description: "同日按代码去重后的通过组与否决组；缺否决样本不推断漏选率。",
    groupKey: "by_gate",
    labels: { passed: "通过", rejected: "否决", unknown: "未判定" },
  },
  {
    key: "score",
    title: "综合分区间",
    description: "按入选当时综合分分组；高分是否持续领先需跨区间复核。",
    groupKey: "by_score_band",
    labels: { ">=80": "80 分以上", "70-80": "70–80", "60-70": "60–70", "<60": "60 以下", unknown: "缺分数" },
  },
  {
    key: "rank",
    title: "排名区间",
    description: "按当日排名分组；同时核对各组成熟样本与覆盖天数。",
    groupKey: "by_rank_band",
    labels: { "1-5": "第 1–5 名", "6-10": "第 6–10 名", "11-20": "第 11–20 名", "21+": "第 21 名及以后", unknown: "缺排名" },
  },
  {
    key: "first_repeat",
    title: "首次 / 重复入榜",
    description: "重复仅指所选区间内再次出现的候选；样本范围见说明。",
    groupKey: "by_first_repeat",
    labels: { first: "首次入榜", repeat: "重复入榜", unknown: "未判定" },
  },
];

function rateToPct(value: unknown): number | null {
  const number = finite(value);
  return number == null ? null : number * 100;
}

function horizonGroup(
  key: string,
  label: string,
  group: ScanQualityGroup | null | undefined,
  horizon: Horizon,
  baselineMean: number | null,
  isPrimary: boolean
): HorizonGroupMetrics {
  const byHorizon = group?.by_horizon?.[String(horizon)];
  const mean = finite(byHorizon?.mean_net_return_pct);
  return {
    key,
    label,
    samples: group?.samples ?? 0,
    valid: byHorizon?.valid ?? 0,
    stocks: group?.stocks ?? 0,
    days: group?.days ?? 0,
    meanNetReturnPct: mean,
    winRatePct: rateToPct(byHorizon?.win_rate),
    diffVsBaselinePct:
      mean != null && baselineMean != null ? mean - baselineMean : null,
    // 中位数/机会率等只在主窗口后端字段里存在；非主窗口必须留空，
    // 防止明细把它们当作当前窗口指标展示。
    avgMaxOpportunityPct: isPrimary ? finite(group?.mean_max_opportunity_pct) : null,
    missedOpportunityPct: isPrimary ? rateToPct(group?.missed_opportunity_rate) : null,
    group: group ?? null,
  };
}

export function computeHorizonView(
  data: ScanQuality,
  horizon: Horizon
): HorizonView {
  const primary = primaryHorizon(data);
  const isPrimary = horizon === primary;
  const baseRaw =
    data.baseline?.by_horizon?.[String(horizon)]?.mean_net_return_pct ?? null;
  const baselineMean = finite(baseRaw);
  const baseline = horizonGroup(
    "baseline",
    "全部已记录候选",
    data.baseline,
    horizon,
    baselineMean,
    isPrimary
  );
  const groupsByGate = data.groups?.by_gate || {};
  const passed = groupsByGate.passed
    ? horizonGroup("passed", "通过组", groupsByGate.passed, horizon, baselineMean, isPrimary)
    : null;
  const rejected = groupsByGate.rejected
    ? horizonGroup("rejected", "否决组", groupsByGate.rejected, horizon, baselineMean, isPrimary)
    : null;
  const dimensions = DIMENSION_DEFS.map((definition) => {
    const groups = (data.groups?.[definition.groupKey] || {}) as Record<
      string,
      ScanQualityGroup
    >;
    const rows = Object.entries(groups).map(([key, group]) =>
      horizonGroup(
        key,
        definition.labels[key] ?? key,
        group,
        horizon,
        baselineMean,
        isPrimary
      )
    );
    return {
      key: definition.key,
      title: definition.title,
      description: definition.description,
      rows,
    };
  });
  const coverageRaw = data.coverage || {};
  const byHorizon =
    (coverageRaw.by_horizon as Record<string, Record<string, number>> | undefined) ||
    {};
  const horizonCoverage = byHorizon[String(horizon)] || {};
  const excluded =
    (coverageRaw.excluded as Record<string, number> | undefined) || {};
  const coverNumber = (key: string) => {
    const value = finite(coverageRaw[key]);
    return value == null ? 0 : value;
  };
  const coverageGap =
    data.coverage_gap ||
    (!rejected
      ? "缺少历史否决候选：无法估计漏选率，只描述已持久化候选。"
      : null);
  const spread = (data.spread || null) as Record<string, unknown> | null;
  const bootstrap =
    spread && typeof spread.bootstrap === "object" && spread.bootstrap
      ? (spread.bootstrap as Record<string, unknown>)
      : null;
  const mainWindowExtra =
    horizon === primary
      ? {
          label: `主窗口 ${horizon} 日`,
          baselineMedian: finite(data.baseline?.median_net_return_pct),
          baselineDateEqual: finite(data.baseline?.date_equal_mean_return_pct),
          baselineMissedOpportunity: rateToPct(
            data.baseline?.missed_opportunity_rate
          ),
          spreadValue: finite(spread?.value),
          spreadLow: finite(bootstrap?.low),
          spreadHigh: finite(bootstrap?.high),
          spreadStatus:
            typeof bootstrap?.status === "string" ? bootstrap.status : null,
        }
      : null;
  const horizonHasData =
    baseline.valid > 0 ||
    (passed?.valid ?? 0) > 0 ||
    (rejected?.valid ?? 0) > 0 ||
    dimensions.some((dimension) => dimension.rows.some((row) => row.valid > 0));
  return {
    horizon,
    primary,
    isPrimary,
    horizonHasData,
    baseline,
    passed,
    rejected,
    dimensions,
    coverage: {
      daysWithScan: coverNumber("days_with_scan"),
      rawContributions: coverNumber("raw_contributions"),
      canonicalCandidates: coverNumber("canonical_candidates"),
      duplicateContributions: coverNumber("duplicate_contributions"),
      matureSamples: coverNumber("mature_samples"),
      horizonValid: finite(horizonCoverage.valid) ?? 0,
      horizonImmature: finite(horizonCoverage.immature) ?? 0,
      horizonMissingExitBar: finite(horizonCoverage.missing_exit_bar) ?? 0,
      excludedImmature: finite(excluded.immature) ?? 0,
      excludedEntryInvalid: finite(excluded.entry_bar_invalid) ?? 0,
      excludedOneWord: finite(excluded.one_word_board_unfillable) ?? 0,
    },
    coverageGap,
    mainWindowExtra,
  };
}

export interface SelectionTrendPoint {
  key: string;
  label: string;
  range: string;
  totalRows: number;
  /** 命中率正式分母（严格成熟 / 宽松 completed ∩ 严格成熟）。 */
  matureCount: number;
  winCount: number;
  /** 平均最大潜在涨幅的实际有效样本数（后端均值分母）。 */
  avgReturnCount: number;
  /** 峰值前不利波动的有效样本数。 */
  drawdownCount: number;
  pendingCount: number;
  pendingRecomputeCount: number;
  partialCount: number;
  otherCount: number;
  winRatePct: number | null;
  avgReturnPct: number | null;
  avgDrawdownPct: number | null;
}

/** 与后端 review/strict_metrics.PARTIAL_REASONS 保持同源。 */
export const PARTIAL_REVIEW_REASONS = new Set([
  "partial_window",
  "partial_missing_bars",
]);

function startOfWeek(dateText: string): string {
  const date = new Date(`${dateText}T00:00:00Z`);
  if (Number.isNaN(date.getTime())) return dateText;
  const day = date.getUTCDay();
  const diff = day === 0 ? -6 : 1 - day;
  date.setUTCDate(date.getUTCDate() + diff);
  return date.toISOString().slice(0, 10);
}

function caliberFields(caliber: ReviewCaliber) {
  return caliber === "strict"
    ? {
        returnField: "strict_max_return_5d" as const,
        drawdownField: "strict_max_drawdown_5d" as const,
        statusField: "strict_review_status" as const,
        reasonField: "strict_review_reason" as const,
      }
    : {
        returnField: "max_return_5d" as const,
        drawdownField: "max_drawdown_5d" as const,
        statusField: "review_status" as const,
        reasonField: null,
      };
}

/**
 * 命中条件与 dragon_quant/scan/storage/dragons.py:_win 完全一致：
 * 收益 > 0 且峰值前不利波动 > -5（严格大于），任一侧为 NULL 不计命中。
 */
export function isTrendWin(
  ret: unknown,
  drawdown: unknown
): boolean {
  const r = finite(ret);
  const d = finite(drawdown);
  return r != null && d != null && r > 0 && d > -5;
}

/** 严格成熟：严格已审 completed 且排除全部 partial 原因。 */
function strictMature(row: Dragon): boolean {
  const status = row.strict_review_status;
  if (row.strict_reviewed !== true) return false;
  if (status !== "completed") return false;
  if (row.strict_review_reason && PARTIAL_REVIEW_REASONS.has(row.strict_review_reason)) {
    return false;
  }
  return true;
}

/** 宽松正式分母：宽松 completed 与严格成熟样本的交集（同 summarize_review_rows）。 */
function looseMature(row: Dragon): boolean {
  return row.review_status === "completed" && strictMature(row);
}

export function isMatureDragon(row: Dragon, caliber: ReviewCaliber): boolean {
  return caliber === "strict" ? strictMature(row) : looseMature(row);
}

export function isPendingDragon(row: Dragon, caliber: ReviewCaliber): boolean {
  if (isPartialDragon(row, caliber)) return false;
  const fields = caliberFields(caliber);
  const status = row[fields.statusField] as string | null | undefined;
  const derived = row.derived_status ?? null;
  if (status === "pending" || status === "pending_recompute") return true;
  if (derived === "pending" || derived === "pending_recompute") {
    // 宽松：宽松 completed 但严格待重算属于「待重算」而不是已成熟。
    return !isMatureDragon(row, caliber);
  }
  if (caliber === "strict" && row.strict_reviewed !== true && !status) return false;
  return false;
}

export function isPendingRecomputeDragon(
  row: Dragon,
  _caliber: ReviewCaliber
): boolean {
  if (isPartialDragon(row, _caliber)) return false;
  if (row.derived_status === "pending_recompute") return true;
  if (row.strict_review_status === "pending_recompute") return true;
  if (
    row.strict_reviewed !== true &&
    (row.review_status === "completed" || row.review_status === "no_entry")
  ) {
    return true;
  }
  return false;
}

export function isPartialDragon(row: Dragon, _caliber: ReviewCaliber): boolean {
  if (row.strict_review_status === "partial") return true;
  if (
    row.strict_review_reason &&
    PARTIAL_REVIEW_REASONS.has(row.strict_review_reason)
  ) {
    return true;
  }
  return false;
}

export function computeSelectionTrend(
  rows: Dragon[],
  caliber: ReviewCaliber,
  granularity: "week" | "month"
): SelectionTrendPoint[] {
  const fields = caliberFields(caliber);
  const buckets = new Map<string, Dragon[]>();
  for (const row of rows || []) {
    if (!row.trade_date) continue;
    const key =
      granularity === "month"
        ? row.trade_date.slice(0, 7)
        : startOfWeek(row.trade_date);
    const list = buckets.get(key) ?? [];
    list.push(row);
    buckets.set(key, list);
  }
  const points: SelectionTrendPoint[] = [];
  for (const [key, items] of buckets.entries()) {
    const dates = items.map((item) => item.trade_date).sort();
    // 命中率分母严格按后端口径；均值分母：严格=严格成熟、宽松=宽松 completed。
    const eligible = items.filter((item) => isMatureDragon(item, caliber));
    const avgPool =
      caliber === "strict"
        ? eligible
        : items.filter((item) => item.review_status === "completed");
    const winCount = eligible.filter((item) =>
      isTrendWin(item[fields.returnField], item[fields.drawdownField])
    ).length;
    const returnValues = avgPool
      .map((item) => finite(item[fields.returnField]))
      .filter((value): value is number => value != null);
    const drawdownValues = eligible
      .map((item) => finite(item[fields.drawdownField]))
      .filter((value): value is number => value != null);
    const partialCount = items.filter((item) => isPartialDragon(item, caliber)).length;
    const pendingRecomputeCount = items.filter((item) =>
      isPendingRecomputeDragon(item, caliber)
    ).length;
    const pendingCount = items.filter(
      (item) =>
        isPendingDragon(item, caliber) &&
        !isPendingRecomputeDragon(item, caliber)
    ).length;
    const accounted = eligible.length + partialCount + pendingCount + pendingRecomputeCount;
    points.push({
      key,
      label:
        granularity === "month"
          ? key
          : `${key.slice(5)} 周`,
      range: `${dates[0]} ~ ${dates[dates.length - 1]}`,
      totalRows: items.length,
      matureCount: eligible.length,
      winCount,
      avgReturnCount: returnValues.length,
      drawdownCount: drawdownValues.length,
      pendingCount,
      pendingRecomputeCount,
      partialCount,
      otherCount: Math.max(0, items.length - accounted),
      winRatePct: eligible.length ? (winCount / eligible.length) * 100 : null,
      avgReturnPct: returnValues.length
        ? returnValues.reduce((sum, value) => sum + value, 0) / returnValues.length
        : null,
      avgDrawdownPct: drawdownValues.length
        ? drawdownValues.reduce((sum, value) => sum + value, 0) / drawdownValues.length
        : null,
    });
  }
  return points.sort((a, b) => a.key.localeCompare(b.key));
}

export function filterByTrendPeriod(
  rows: Dragon[],
  periodKey: string | null,
  granularity: "week" | "month"
): Dragon[] {
  if (!periodKey) return rows;
  return rows.filter((row) => {
    if (!row.trade_date) return false;
    const key =
      granularity === "month"
        ? row.trade_date.slice(0, 7)
        : startOfWeek(row.trade_date);
    return key === periodKey;
  });
}

export function periodFilterLabel(
  periodKey: string,
  granularity: "week" | "month"
): string {
  return granularity === "month" ? `${periodKey} 月` : `${periodKey} 起始周`;
}
