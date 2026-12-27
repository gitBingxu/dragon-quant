// 选股页展示类型与局部明细期间筛选助手（零 React / 零业务统计公式）。
// 窗口统计差值（horizon_views）与最终榜单周/月趋势由共享 Python 用例提供。

import type { Dragon } from "../api/dragons";
import type { ScanQuality, ScanQualityGroup } from "../api/research";

export type Horizon = 1 | 3 | 5;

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

export function horizonOptions(data: ScanQuality | null): Horizon[] {
  const server = data?.horizon_options;
  if (Array.isArray(server) && server.length) {
    return server.filter(
      (value): value is Horizon => value === 1 || value === 3 || value === 5
    );
  }
  return [1, 3, 5];
}

export function primaryHorizon(data: ScanQuality | null): Horizon {
  const server = data?.primary_horizon;
  return server === 1 || server === 5 ? server : 3;
}

function startOfWeek(dateText: string): string {
  const date = new Date(`${dateText}T00:00:00Z`);
  if (Number.isNaN(date.getTime())) return dateText;
  const day = date.getUTCDay();
  const diff = day === 0 ? -6 : 1 - day;
  date.setUTCDate(date.getUTCDate() + diff);
  return date.toISOString().slice(0, 10);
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
