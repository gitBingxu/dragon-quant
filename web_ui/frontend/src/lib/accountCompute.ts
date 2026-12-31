// 操盘页纯前端展示与局部筛选助手（零 React / 零业务统计公式）。
// 所有业务统计（月度/回撤/基准/分组/贡献/批次比较/交割配对）由共享 Python
// `research account --view analysis` / `/api/research/account-analysis` 提供。

import type {
  AccountPosition,
  AccountTimelineEvent,
  AccountTrade,
} from "../api/account";

export type {
  BenchmarkComparison,
  ComparisonSide,
  ContributionHighlights,
  ContributionPrecision,
  ContributionRankingRow,
  DiagnosticGroupRow,
  DrawdownEpisode,
  EntryContribution,
  GroupDimension,
  GroupDrilldown,
  MonthlyReturnRow,
  RunComparison,
  SameStartBenchmark,
} from "../api/account";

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
