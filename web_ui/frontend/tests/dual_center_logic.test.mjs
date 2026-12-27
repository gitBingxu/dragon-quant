// 纯计算回归（Node 24 --experimental-strip-types，零第三方依赖）。
// 覆盖方案数值验收、统计口径、分组下钻边界、实验分期与选股窗口口径。
import test from "node:test";
import assert from "node:assert/strict";

import {
  buildPositionGroups,
  buildSameStartBenchmark,
  compareAccountRuns,
  computeBenchmarkComparison,
  computeDrawdownEpisode,
  computeMonthlyReturns,
  computeSharpe,
  filterPositions,
  getContributionHighlights,
  matchTradesToPositions,
  normalizeContributionBasis,
} from "../src/lib/accountCompute.ts";
import {
  computeHorizonView,
  computeSelectionTrend,
  filterByTrendPeriod,
  horizonOptions,
  isMatureDragon,
  isTrendWin,
  primaryHorizon,
} from "../src/lib/scanCompute.ts";
import {
  DEFAULT_DRAGON_STATUS,
  displayStatus,
  dragonStatusLabel,
  filterDragonsByStatus,
  normalizeDragonStatus,
} from "../src/lib/caliber.ts";
import { buildExperimentReportView } from "../src/lib/experimentView.ts";
import { buildEquityChart, chartGeometry, returnTone } from "../src/lib/chart.ts";

const baseSnap = {
  cash: 0,
  market_value: 0,
  daily_return: 0,
  cumulative_return: 0,
  drawdown: 0,
  position_code: "",
  position_name: "",
  position_qty: 0,
  position_cost: null,
  position_market_price: null,
  position_unrealized_return: null,
};

const snaps = (values, dates, drawdowns = null) =>
  values.map((value, index) => ({
    ...baseSnap,
    trade_date: dates[index],
    cash: value,
    total_equity: value,
    drawdown: drawdowns ? drawdowns[index] : 0,
    cumulative_return: value == null ? 0 : (value / 100 - 1) * 100,
  }));

test("权益配色按原批次累计收益，过零时插值硬切换", () => {
  const data = snaps([90, 130, 120, 100, 100, 80], [
    "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12",
  ]);
  const chart = buildEquityChart(data, [], chartGeometry(800));
  const { equityColorStops: stops } = chart;
  assert.equal(chart.points[0].sameStartReturnPct, 0);
  assert.equal(stops[0].tone, "down");
  assert.equal(stops[1].tone, "down");
  assert.equal(stops[2].tone, "up");
  assert.ok(Math.abs(stops[1].offset - 0.05) < 1e-10);
  assert.equal(stops[1].offset, stops[2].offset);
  assert.deepEqual(stops.slice(4, 8).map((stop) => stop.tone), ["up", "up", "up", "up"]);
  assert.deepEqual(stops.slice(8).map((stop) => stop.tone), ["flat", "flat", "down", "down"]);
  assert.equal(returnTone(0), "flat");
  assert.equal(returnTone(null), "flat");
  assert.equal(returnTone(NaN), "flat");
  assert.deepEqual(buildEquityChart([data[1]], [], chartGeometry(420)).equityColorStops,
    [{ offset: 0, tone: "up" }, { offset: 1, tone: "up" }]);
});

const trendRow = (overrides = {}) => ({
  source: "v2",
  trade_date: "2026-08-03",
  code: "600001",
  name: "样例",
  scan_id: "v2_x",
  rank: 1,
  composite_score: 80,
  board_count: 1,
  open_px: 10,
  close_px: 11,
  high_px: 11,
  low_px: 10,
  pct: 10,
  turnover_rate: 10,
  amount: 1e8,
  market_cap: 1e9,
  concepts: [],
  report_text: "",
  is_true_dragon: true,
  buy_date: "2026-08-03",
  buy_price: 10,
  max_return_5d: 2,
  max_drawdown_5d: -2,
  max_return_hold_days: 3,
  review_status: "completed",
  version: "1",
  strict_buy_date: "2026-08-03",
  strict_buy_price: 10,
  strict_max_return_5d: 2,
  strict_max_drawdown_5d: -2,
  strict_max_return_hold_days: 3,
  strict_review_status: "completed",
  strict_review_reason: null,
  strict_reviewed: true,
  derived_status: "completed",
  ...overrides,
});

test("数值验收：月度收益、全段、回撤与修复", () => {
  const dates = ["2026-01-15", "2026-01-30", "2026-02-10", "2026-02-27"];
  const data = snaps([110, 99, 108, 110], dates, [0, -10, -1.82, 0]);
  const monthly = computeMonthlyReturns(data, 100);
  assert.equal(monthly.length, 2);
  assert.equal(Number(monthly[0].returnPct.toFixed(2)), -1);
  assert.equal(Number(monthly[1].returnPct.toFixed(2)), 11.11);
  assert.equal(monthly[0].from, "2026-01-15");
  assert.equal(monthly[0].to, "2026-01-30");
  assert.equal(Number(((110 / 100 - 1) * 100).toFixed(2)), 10);

  const episode = computeDrawdownEpisode(data, 100, { maxDrawdown: -10 });
  assert.equal(episode.hasDrawdown, true);
  assert.equal(Number(episode.amountPct.toFixed(1)), -10);
  assert.equal(episode.peakDate, "2026-01-15");
  assert.equal(episode.troughDate, "2026-01-30");
  assert.equal(episode.recoveryDate, "2026-02-27");
  assert.equal(episode.recovered, true);
  assert.equal(episode.ongoing, false);
  assert.equal(episode.durationPeakToTroughDays, 1);
  assert.equal(episode.durationToRecoveryDays, 3);

  const noRecovery = computeDrawdownEpisode(data.slice(0, 3), 100, {
    maxDrawdown: -10,
  });
  assert.equal(noRecovery.recovered, false);
  assert.equal(noRecovery.recoveryDate, null);
  assert.equal(noRecovery.ongoing, true);
  assert.equal(noRecovery.endDate, "2026-02-10");
  assert.equal(noRecovery.durationToRecoveryDays, 2);
});

test("回撤：缺区间外前高日期不猜测、继承 start_peak_equity 与 0 回撤不虚构", () => {
  const dates = ["2026-01-15", "2026-01-16", "2026-01-19"];
  const data = snaps([99, 98, 97], dates, [-1, -2, -3]);
  const episode = computeDrawdownEpisode(data, 100);
  assert.equal(episode.peakDate, null);
  assert.equal(episode.peakDateUnknown, true);
  assert.equal(episode.peakEquity, 100);
  assert.equal(Number(episode.amountPct.toFixed(2)), -3);
  assert.equal(episode.troughDate, "2026-01-19");
  assert.equal(episode.durationPeakToTroughDays, null);
  assert.equal(episode.ongoing, true);

  // 旧增量批次继承前高（start_peak_equity）且金额与 run.max_drawdown 对齐
  const inherited = computeDrawdownEpisode(
    snaps([90, 95, 101], dates, [-25, -20.83, -15.83]),
    120,
    { startPeakEquity: 120, maxDrawdown: -25 }
  );
  assert.equal(inherited.amountPct, -25);
  assert.equal(inherited.peakDate, null);
  assert.equal(inherited.peakDateUnknown, true);
  assert.equal(inherited.peakEquity, 120);
  assert.equal(inherited.troughDate, "2026-01-15");
  assert.equal(inherited.recovered, false);
  assert.equal(inherited.recoveryDate, null);
  assert.equal(inherited.ongoing, true);

  // 快照 drawdown 偏差为 0 但继承前高高于窗口内权益：前高日期仍写未知
  const stalePeak = computeDrawdownEpisode(
    snaps([90, 80, 100], dates, [0, -11.11, 11.11]),
    100,
    { startPeakEquity: 120, maxDrawdown: -20 }
  );
  assert.equal(stalePeak.peakDate, null);
  assert.equal(stalePeak.peakDateUnknown, true);
  assert.equal(stalePeak.peakEquity, 120);

  const flat = computeDrawdownEpisode(
    snaps([100000, 100000, 100000], dates, [0, 0, 0]),
    100000,
    { startPeakEquity: 100000, maxDrawdown: 0 }
  );
  assert.equal(flat.hasDrawdown, false);
  assert.equal(flat.amountPct, 0);
  assert.equal(flat.peakDate, dates[0]);
  assert.equal(flat.peakDateUnknown, false);
  assert.equal(flat.troughDate, null);
  assert.equal(flat.recoveryDate, null);

  // null 权益不能被 Number(null) 当成 0 参与回撤
  const withNull = computeDrawdownEpisode(
    [
      { ...baseSnap, trade_date: "2026-01-15", total_equity: 100, drawdown: 0 },
      { ...baseSnap, trade_date: "2026-01-16", total_equity: null, drawdown: null },
      { ...baseSnap, trade_date: "2026-01-19", total_equity: 98, drawdown: -2 },
    ],
    100
  );
  assert.equal(withNull.troughDate, "2026-01-19");
  assert.equal(Number(withNull.amountPct.toFixed(2)), -2);
});

test("回撤：以历史前高到谷底的最大回撤为准，不是全期最低权益", () => {
  const dates = ["2026-01-15", "2026-01-16", "2026-01-19", "2026-01-20"];
  const data = snaps([100, 120, 90, 121], dates, [0, 0, -25, 0.83]);
  const episode = computeDrawdownEpisode(data, 100);
  assert.equal(episode.peakDate, "2026-01-16");
  assert.equal(episode.troughDate, "2026-01-19");
  assert.equal(Number(episode.amountPct.toFixed(1)), -25);
  assert.equal(episode.recoveryDate, "2026-01-20");
  assert.equal(episode.durationPeakToTroughDays, 1);
  assert.equal(episode.durationToRecoveryDays, 2);
});

test("相对上证：首末同日收盘收益差与缺首日/末日指数", () => {
  const dates = ["2026-01-15", "2026-01-30", "2026-02-10", "2026-02-27"];
  const data = snaps([110, 99, 108, 110], dates);
  const benchmark = [
    { trade_date: dates[0], close: 100, total_equity: 100, cumulative_return: 0 },
    { trade_date: dates[3], close: 102, total_equity: 102, cumulative_return: 2 },
  ];
  const comparison = computeBenchmarkComparison(data, benchmark);
  assert.equal(comparison.available, true);
  assert.equal(Number(comparison.accountReturnPct.toFixed(4)), 0);
  assert.equal(Number(comparison.benchmarkReturnPct.toFixed(4)), 2);
  assert.equal(Number(comparison.diffPctPoints.toFixed(4)), -2);

  const missingFirst = computeBenchmarkComparison(data, benchmark.slice(1));
  assert.equal(missingFirst.available, false);
  assert.equal(missingFirst.reason, "missing_first");
  assert.equal(missingFirst.diffPctPoints, null);

  const missingLast = computeBenchmarkComparison(data, benchmark.slice(0, 1));
  assert.equal(missingLast.available, false);
  assert.equal(missingLast.reason, "missing_last");

  const invalidClose = computeBenchmarkComparison(data, [
    { trade_date: dates[0], close: 0, total_equity: 0, cumulative_return: 0 },
    benchmark[1],
  ]);
  assert.equal(invalidClose.available, false);
});

test("同起点基准：按账户首日收盘归一，首末缺失不冒充同起点", () => {
  const dates = ["2026-01-15", "2026-01-16", "2026-01-19"];
  const data = snaps([100500, 100000, 101000], dates, [0, -0.5, 0]);
  const benchmark = [
    { trade_date: dates[0], close: 100, total_equity: 100000, cumulative_return: 0 },
    { trade_date: dates[1], close: 96, total_equity: 96000, cumulative_return: -4 },
    { trade_date: dates[2], close: 102, total_equity: 102000, cumulative_return: 2 },
  ];
  const normalized = buildSameStartBenchmark(data, benchmark);
  assert.equal(normalized.available, true);
  assert.equal(normalized.points[0].total_equity, 100500);
  assert.equal(normalized.points[0].cumulative_return, 0);
  assert.equal(normalized.points[2].total_equity, 100500 * 1.02);
  assert.equal(Number(normalized.points[2].cumulative_return.toFixed(2)), 2);

  const missingFirst = buildSameStartBenchmark(data, benchmark.slice(1));
  assert.equal(missingFirst.available, false);
  assert.equal(missingFirst.reason, "missing_first");
  assert.equal(missingFirst.points.length, 0);

  const missingLast = buildSameStartBenchmark(data, benchmark.slice(0, 2));
  assert.equal(missingLast.available, false);
  assert.equal(missingLast.reason, "missing_last");

  const invalid = buildSameStartBenchmark(data, [
    { ...benchmark[0], close: null },
    ...benchmark.slice(1),
  ]);
  assert.equal(invalid.available, false);
  assert.equal(invalid.reason, "missing_first");

  const gap = buildSameStartBenchmark(data, [benchmark[0], benchmark[2]]);
  assert.equal(gap.available, true);
  assert.equal(gap.forwardFillSuspected, true);
});

test("年化夏普：相邻日收益、样本标准差、零波动、不足样本与 null", () => {
  const values = [100, 110, 99, 108, 110];
  const returns = values.slice(1).map((value, index) => value / values[index] - 1);
  const mean = returns.reduce((a, b) => a + b, 0) / returns.length;
  const variance =
    returns.reduce((sum, value) => sum + (value - mean) ** 2, 0) /
    (returns.length - 1);
  const expected = (mean / Math.sqrt(variance)) * Math.sqrt(252);
  const actual = computeSharpe(values);
  assert.ok(Math.abs(actual - expected) < 1e-9);

  assert.equal(computeSharpe([100, 110]), null);
  assert.equal(computeSharpe([100, 110, 121]), null);
  assert.equal(computeSharpe([100, 100, 100]), null);
  assert.equal(computeSharpe([0, 100, 110]), null);
  assert.equal(computeSharpe([100, 110, 100], 252, 0), computeSharpe([100, 110, 100]));
  assert.equal(computeSharpe([100, null, 110]), null);
});

test("分组诊断：只使用 realized_pnl、零收益不全赢全亏、重复开仓与未平仓", () => {
  const base = {
    name: "示例",
    entry_price: 10,
    exit_price: 11,
    qty: 100,
    entry_signal: {},
    exit_signal: {},
    exit_date: "2026-02-01",
    post_exit_max_return: null,
    post_exit_max_drawdown: null,
    post_exit_window_days: null,
  };
  const positions = [
    {
      ...base,
      code: "600001",
      entry_date: "2026-01-02",
      entry_reason_code: "buy_open_ma5_pullback",
      exit_reason_code: "hard_stop_loss",
      hold_days: 3,
      realized_return: 5,
      realized_pnl: 500,
      period_pnl: 480,
      status: "closed",
    },
    {
      ...base,
      code: "600001",
      entry_date: "2026-01-10",
      entry_reason_code: "buy_dragon_comeback",
      exit_reason_code: "hard_stop_loss",
      hold_days: 3,
      realized_return: -2,
      realized_pnl: null,
      period_pnl: -200,
      status: "closed",
    },
    {
      ...base,
      code: "600001",
      entry_date: "2026-01-12",
      entry_reason_code: "buy_dragon_comeback",
      exit_reason_code: "",
      hold_days: 0,
      realized_return: 0,
      realized_pnl: 0,
      period_pnl: 0,
      status: "open",
    },
  ];
  const buy = buildPositionGroups(positions, "buy");
  assert.equal(buy.length, 2);
  const ma5 = buy.find((row) => row.key === "buy_open_ma5_pullback");
  assert.equal(ma5.count, 1);
  assert.equal(ma5.flags.includes("小样本"), true);
  assert.equal(ma5.flags.includes("全赢"), true);
  assert.equal(ma5.profitLossRatio, null);
  assert.equal(ma5.netPnlAmount, 500);

  const comeback = buy.find((row) => row.key === "buy_dragon_comeback");
  assert.equal(comeback.count, 1);
  // realized_pnl 缺失时不回填 period_pnl，也不混算
  assert.equal(comeback.amountCoverage, "none");
  assert.equal(comeback.amountKnown, 0);
  assert.equal(comeback.netPnlAmount, null);
  assert.equal(comeback.flags.includes("金额覆盖不足"), true);
  assert.equal(comeback.flags.includes("全亏"), true);

  const stock = buildPositionGroups(positions, "stock");
  assert.equal(stock.length, 1);
  assert.equal(stock[0].count, 2, "同代码两次平仓不能合并为一次");
  assert.equal(stock[0].amountCoverage, "partial");
  assert.equal(stock[0].amountKnown, 1);
  assert.equal(stock[0].netPnlAmount, 500);

  const hold = buildPositionGroups(positions, "hold");
  assert.equal(hold[0].key, "3");

  // 零收益组不能同时全赢全亏
  const zero = buildPositionGroups(
    [
      {
        ...positions[0],
        entry_reason_code: "buy_zero",
        realized_return: 0,
        realized_pnl: 0,
        period_pnl: 0,
      },
    ],
    "buy"
  );
  assert.equal(zero[0].flags.includes("全赢"), false);
  assert.equal(zero[0].flags.includes("全亏"), false);

  const overlap = filterPositions(positions, {
    dateFrom: "2026-01-05",
    dateTo: "2026-01-08",
  });
  assert.equal(overlap.length, 1);
  assert.equal(overlap[0].entry_date, "2026-01-02");
});

test("交割与持仓期间配对：重复开仓/未平/部分退出/无法可靠归属", () => {
  const trade = (overrides) => ({
    trade_date: "2026-01-02",
    code: "600001",
    name: "示例",
    side: "BUY",
    price: 10,
    qty: 1000,
    amount: 10000,
    fee: 5,
    realized_pnl: null,
    cash_after: 0,
    position_after: 1000,
    reason_code: "buy_open_ma5_pullback",
    reason_text: "",
    signal: {},
    ...overrides,
  });
  const pos = (overrides) => ({
    code: "600001",
    name: "示例",
    entry_date: "2026-01-02",
    exit_date: "2026-01-05",
    entry_price: 10,
    exit_price: 11,
    qty: 1000,
    entry_reason_code: "buy_open_ma5_pullback",
    exit_reason_code: "hard_stop_loss",
    entry_signal: {},
    exit_signal: {},
    realized_return: 5,
    hold_days: 3,
    status: "closed",
    post_exit_max_return: null,
    post_exit_max_drawdown: null,
    post_exit_window_days: null,
    ...overrides,
  });
  const trades = [
    trade({ trade_date: "2026-01-02", side: "BUY", reason_code: "buy_open_ma5_pullback" }),
    trade({ trade_date: "2026-01-05", side: "SELL", reason_code: "hard_stop_loss", qty: 500 }),
    trade({ trade_date: "2026-01-06", side: "SELL", reason_code: "hard_stop_loss", qty: 500 }),
    // 另一批重复开仓（非重叠窗口）
    trade({ trade_date: "2026-01-08", side: "BUY", reason_code: "buy_dragon_comeback" }),
    trade({ trade_date: "2026-01-09", side: "SELL", reason_code: "hard_stop_loss" }),
    // 未平仓持仓的买入（不在闭仓窗口内，不得串入）
    trade({ trade_date: "2026-01-12", side: "BUY", reason_code: "buy_open_ma5_pullback" }),
  ];
  const positions = [
    pos({ entry_date: "2026-01-02", exit_date: "2026-01-06", entry_reason_code: "buy_open_ma5_pullback" }),
    pos({ entry_date: "2026-01-08", exit_date: "2026-01-09", entry_reason_code: "buy_dragon_comeback" }),
    pos({ entry_date: "2026-01-12", exit_date: "", status: "open", entry_reason_code: "buy_open_ma5_pullback" }),
  ];
  const match = matchTradesToPositions(positions, trades);
  assert.equal(match.ambiguous, false);
  assert.equal(match.trades.length, 5, "两次闭仓买+部分卖出都包含，未平仓交易不混入");
  assert.equal(match.trades.some((row) => row.trade_date === "2026-01-12"), false);
  assert.equal(match.trades.filter((row) => row.side === "SELL").length, 3);

  // 同日重复开仓无法区分交割归属 → 仅原始持仓
  const ambiguous = matchTradesToPositions(
    [
      pos({ entry_date: "2026-01-02", exit_date: "2026-01-05", entry_reason_code: "buy_a" }),
      pos({ entry_date: "2026-01-02", exit_date: "2026-01-06", entry_reason_code: "buy_b" }),
    ],
    [
      trade({ trade_date: "2026-01-02", side: "BUY", reason_code: "buy_a" }),
      trade({ trade_date: "2026-01-02", side: "BUY", reason_code: "buy_b" }),
      trade({ trade_date: "2026-01-05", side: "SELL" }),
      trade({ trade_date: "2026-01-06", side: "SELL" }),
    ]
  );
  assert.equal(ambiguous.ambiguous, true);
  assert.equal(ambiguous.trades.length, 0);

  // 持仓缺可配对交割也不可靠归属
  const missing = matchTradesToPositions([pos()], profile_filter_safe(trades, "SELL"));
  assert.equal(missing.ambiguous, true);
});

function profile_filter_safe(trades, side) {
  return trades.filter((row) => row.side === side);
}

test("贡献集中度：precise/period_pnl 统一精确，对账失败/缺金额/not_provided 禁排名", () => {
  assert.equal(normalizeContributionBasis("precise"), "precise");
  assert.equal(normalizeContributionBasis("period_pnl"), "precise");
  assert.equal(normalizeContributionBasis("not_provided"), "unavailable");
  assert.equal(normalizeContributionBasis("unknown"), "unknown");
  const stats = (overrides = {}) => ({
    initial_cash: 100000,
    start_equity: 100000,
    total_trades: 2,
    contribution_basis: "precise",
    precise_attribution_count: 2,
    period_complete: true,
    unknown_rows: 0,
    reconciliation: { diff: 0, within_tolerance: true, tolerance: 0.05 },
    rows: [
      {
        reason_code: "__total__",
        label: "合计",
        trades: 2,
        wins: 1,
        win_rate: 50,
        avg_return: 1,
        contribution: 2,
        period_pnl: 2000,
      },
      {
        reason_code: "buy_open_ma5_pullback",
        label: "开盘回踩MA5",
        trades: 1,
        wins: 1,
        win_rate: 100,
        avg_return: 4,
        contribution: 4,
        period_pnl: 4000,
      },
      {
        reason_code: "buy_dragon_comeback",
        label: "龙回头",
        trades: 1,
        wins: 0,
        win_rate: 0,
        avg_return: -2,
        contribution: -2,
        period_pnl: -2000,
      },
    ],
    ...overrides,
  });
  for (const basis of ["precise", "period_pnl"]) {
    const precise = getContributionHighlights(stats({ contribution_basis: basis }));
    assert.equal(precise.precision, "precise");
    assert.equal(precise.reconcilable, true);
    assert.equal(precise.topPositive.label, "开盘回踩MA5");
    assert.equal(precise.topNegative.label, "龙回头");
    assert.equal(precise.concentrationPct, 100);
  }

  const broken = getContributionHighlights(
    stats({ reconciliation: { diff: 9, within_tolerance: false, tolerance: 0.05 } })
  );
  assert.equal(broken.precision, "unavailable");
  assert.equal(broken.topPositive, null);
  assert.equal(broken.topNegative, null);
  assert.equal(broken.concentrationPct, null);

  const incomplete = getContributionHighlights(stats({ period_complete: false }));
  assert.equal(incomplete.precision, "unavailable");
  assert.equal(incomplete.topPositive, null);

  const missingAmount = getContributionHighlights(
    stats({
      rows: [
        {
          reason_code: "buy_open_ma5_pullback",
          label: "开盘回踩MA5",
          trades: 1,
          wins: 1,
          win_rate: 100,
          avg_return: 4,
          contribution: 4,
          period_pnl: null,
        },
        {
          reason_code: "buy_dragon_comeback",
          label: "龙回头",
          trades: 1,
          wins: 0,
          win_rate: 0,
          avg_return: -2,
          contribution: -2,
          period_pnl: -2000,
        },
      ],
    })
  );
  assert.equal(missingAmount.precision, "unavailable");
  assert.equal(missingAmount.topPositive, null);
  assert.match(missingAmount.note, /缺少期间金额|不输出精确归因排名/);

  const notProvided = getContributionHighlights(
    stats({ contribution_basis: "not_provided" })
  );
  assert.equal(notProvided.precision, "unavailable");
  assert.equal(notProvided.topPositive, null);
  assert.notEqual(notProvided.precision, "precise");

  const legacy = getContributionHighlights(
    stats({ contribution_basis: "legacy_approximation" })
  );
  assert.equal(legacy.precision, "approximate");
  assert.match(legacy.note, /近似/);

  const unknown = getContributionHighlights(stats({ contribution_basis: "unknown" }));
  assert.equal(unknown.precision, "unknown");
  assert.equal(unknown.topPositive, null);
});

test("贡献集中度：真空占位组不阻断精确排名，无贡献显示暂无贡献", () => {
  const placeholder = (code) => ({
    reason_code: code,
    label: code,
    trades: 0,
    wins: 0,
    win_rate: null,
    avg_return: null,
    contribution: null,
    period_pnl: null,
    period_codes: 0,
    realized_part: null,
    unrealized_part: null,
    has_open: false,
  });
  const normal = {
    reason_code: "buy_open_ma5_pullback",
    label: "开盘回踩MA5",
    trades: 1,
    wins: 1,
    win_rate: 100,
    avg_return: 4,
    contribution: 1.2,
    period_pnl: 1200,
    period_codes: 1,
    realized_part: 1200,
    unrealized_part: 0,
    has_open: false,
  };
  const total = {
    ...placeholder("__total__"),
    label: "合计",
    trades: 1,
    wins: 1,
    win_rate: 100,
    avg_return: 4,
    contribution: 1.2,
    period_pnl: 1200,
    period_codes: 1,
  };
  const stats = (rows, overrides = {}) => ({
    initial_cash: 100000,
    start_equity: 100000,
    total_trades: 1,
    contribution_basis: "precise",
    precise_attribution_count: 1,
    period_complete: true,
    unknown_rows: 0,
    reconciliation: { diff: 0, within_tolerance: true, tolerance: 0.05 },
    rows,
    ...overrides,
  });
  const empties = [
    placeholder("buy_open_turn_strong"),
    placeholder("buy_divergence_first_break"),
    placeholder("buy_dragon_comeback"),
  ];

  // 1 个正常组 + 3 个真实空占位组：仍可精确排名
  const normalOnly = getContributionHighlights(
    stats([normal, ...empties, total])
  );
  assert.equal(normalOnly.precision, "precise");
  assert.equal(normalOnly.reconcilable, true);
  assert.equal(normalOnly.topPositive.label, "开盘回踩MA5");
  assert.equal(normalOnly.concentrationPct, 100);
  assert.equal(normalOnly.note.includes("缺少期间金额"), false);

  // 全部为空占位组：暂无贡献，不误报对账失败/缺金额
  const none = getContributionHighlights(
    stats([
      ...empties,
      { ...total, trades: 0, wins: 0, win_rate: null, avg_return: null, contribution: null, period_pnl: null, period_codes: 0 },
    ])
  );
  assert.equal(none.precision, "unavailable");
  assert.match(none.note, /暂无本段贡献/);
  assert.equal(none.note.includes("对账"), false);
  assert.equal(none.note.includes("缺少期间金额"), false);
  assert.equal(none.topPositive, null);

  // 0 闭仓但仍有未平仓/期间金额/跨段持仓：不能当空占位排除
  const openOnly = {
    reason_code: "buy_dragon_comeback",
    label: "龙回头",
    trades: 0,
    wins: 0,
    win_rate: null,
    avg_return: null,
    contribution: 0.35,
    period_pnl: 350,
    period_codes: 1,
    realized_part: 0,
    unrealized_part: 350,
    has_open: true,
  };
  const openHighlights = getContributionHighlights(
    stats([...empties, openOnly, { ...total, trades: 0, period_pnl: 350, period_codes: 1, contribution: 0.35 }])
  );
  assert.equal(openHighlights.precision, "precise");
  assert.equal(openHighlights.reconcilable, true);
  assert.equal(openHighlights.topPositive?.label, "龙回头");

  // 非空但缺金额 / 未知行 / 期间不完整仍阻断精确排名
  const missing = {
    ...normal,
    period_pnl: null,
    period_codes: 0,
    realized_part: null,
    unrealized_part: null,
  };
  const missingHighlights = getContributionHighlights(
    stats([missing, ...empties, total])
  );
  assert.equal(missingHighlights.precision, "unavailable");
  assert.match(missingHighlights.note, /缺少期间金额/);
  assert.equal(missingHighlights.topPositive, null);

  const unknownHighlights = getContributionHighlights(
    stats([normal, ...empties, total], { unknown_rows: 1 })
  );
  assert.equal(unknownHighlights.precision, "unavailable");
  assert.equal(unknownHighlights.topPositive, null);

  const incompleteHighlights = getContributionHighlights(
    stats([normal, ...empties, total], { period_complete: false })
  );
  assert.equal(incompleteHighlights.precision, "unavailable");
  assert.equal(incompleteHighlights.topPositive, null);

  const brokenHighlights = getContributionHighlights(
    stats([normal, ...empties, total], {
      reconciliation: { diff: 9, within_tolerance: false, tolerance: 0.05 },
    })
  );
  assert.equal(brokenHighlights.precision, "unavailable");
  assert.equal(brokenHighlights.topPositive, null);
});

test("历史批次对比：真实 strategy_ref、快照日期序列、期初状态、费用与行情质量", () => {
  const ref = (overrides = {}) => ({
    schema_version: 1,
    strategy_id: "user:a",
    snapshot_id: "snap-a",
    params_hash: "params-a",
    toolkit_version: "1.2.3",
    sdk_version: 1,
    params: { ma5: 1 },
    ...overrides,
  });
  const runA = {
    id: 2,
    source: "v2",
    display_name: "方案甲",
    strategy_name: "user:a",
    strategy_params: { ma5: 1 },
    date_from: "2026-07-01",
    date_to: "2026-09-30",
    initial_cash: 100000,
    base_equity: null,
    final_equity: 110000,
    total_return: 10,
    max_drawdown: -8,
    trade_count: 4,
    win_rate: 50,
    created_at: "2026-10-01",
    start_equity: 100000,
    start_positions: [],
    start_state_recorded: true,
    base_run_id: null,
    run_meta: {
      data_quality: "strict_5min",
      strategy_ref: ref(),
      buy_slippage: 0.002,
      commission_rate: 0.0003,
    },
  };
  const runB = {
    ...runA,
    id: 1,
    strategy_params: { ma5: 2 },
    total_return: 4,
    max_drawdown: -12,
    run_meta: {
      ...runA.run_meta,
      strategy_ref: ref({ snapshot_id: "snap-b", params_hash: "params-b", params: { ma5: 2 } }),
    },
  };
  const sumA = {
    start_equity: 100000,
    total_return: 10,
    max_drawdown: -8,
    sharpe: 1.2,
    fees: 30,
    closed_count: 4,
    data_quality: "strict_5min",
  };
  const sumB = { ...sumA, total_return: 4, max_drawdown: -12, sharpe: 0.6, fees: 20 };
  const dates = ["2026-07-01", "2026-07-02", "2026-07-03"];
  const snapshotList = (ds) => ds.map((date) => ({ ...baseSnap, trade_date: date, total_equity: 100 }));
  const ok = compareAccountRuns(runA, sumA, snapshotList(dates), runB, sumB, snapshotList(dates));
  assert.equal(ok.comparable, true);
  assert.equal(ok.differences[0].difference, "6.00 个百分点");
  assert.ok(ok.warnings.some((line) => line.includes("参数差异键")));
  assert.ok(ok.warnings.some((line) => line.includes("冻结策略身份/版本不同")));
  assert.match(ok.current.version, /快照 snap-a/);
  assert.match(ok.current.version, /参数指纹 params-a/);
  assert.equal(ok.current.snapshotDates.length, 3);
  assert.equal(ok.current.startStateLabel, "空仓起点");

  const diffRange = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    { ...runB, date_from: "2026-07-02" },
    sumB,
    snapshotList(dates)
  );
  assert.equal(diffRange.comparable, false);
  assert.ok(diffRange.reasons.some((line) => line.includes("区间")));
  assert.equal(diffRange.differences[0].difference, null);

  const differentCoverage = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    runB,
    sumB,
    snapshotList(["2026-07-01", "2026-07-02"])
  );
  assert.equal(differentCoverage.comparable, false);
  assert.ok(differentCoverage.reasons.some((line) => line.includes("快照日期覆盖")));
  assert.equal(differentCoverage.differences[0].difference, null);

  const inherited = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    { ...runB, start_positions: [{ code: "600001", qty: 100, cost: 10, entry_price: 10, entry_date: "2026-06-30" }] },
    sumB,
    snapshotList(dates)
  );
  assert.equal(inherited.comparable, false);
  assert.ok(inherited.reasons.some((line) => line.includes("期初持仓状态")));

  const unknownStart = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    { ...runB, start_state_recorded: false },
    sumB,
    snapshotList(dates)
  );
  assert.equal(unknownStart.comparable, false);
  assert.ok(unknownStart.reasons.some((line) => line.includes("期初状态")));

  const unknownQuality = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    { ...runB, run_meta: { ...runB.run_meta, data_quality: null } },
    sumB,
    snapshotList(dates)
  );
  assert.equal(unknownQuality.comparable, false);
  assert.equal(unknownQuality.differences[0].difference, null);

  const missingRef = compareAccountRuns(
    { ...runA, run_meta: { data_quality: "strict_5min" } },
    sumA,
    snapshotList(dates),
    runB,
    sumB,
    snapshotList(dates)
  );
  assert.equal(missingRef.comparable, false);
  assert.ok(missingRef.reasons.some((line) => line.includes("strategy_ref")));

  const feeMismatch = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    { ...runB, run_meta: { ...runB.run_meta, commission_rate: 0.001 } },
    sumB,
    snapshotList(dates)
  );
  assert.equal(feeMismatch.comparable, false);
  assert.ok(feeMismatch.reasons.some((line) => line.includes("费用假设")));
  assert.equal(feeMismatch.differences[0].difference, null);

  const feeMissing = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    { ...runB, run_meta: { data_quality: "strict_5min", strategy_ref: runB.run_meta.strategy_ref } },
    sumB,
    snapshotList(dates)
  );
  assert.equal(feeMissing.comparable, false);
  assert.ok(feeMissing.reasons.some((line) => line.includes("费用假设未完整提供")));

  const toolkitMismatch = compareAccountRuns(
    runA,
    sumA,
    snapshotList(dates),
    { ...runB, run_meta: { ...runB.run_meta, strategy_ref: ref({ toolkit_version: "9.9.9" }) } },
    sumB,
    snapshotList(dates)
  );
  assert.equal(toolkitMismatch.comparable, false);
  assert.ok(toolkitMismatch.reasons.some((line) => line.includes("工具链/SDK")));
});

test("入榜趋势：命中条件与后端 _win 一致，严格/宽松分母与状态分离", () => {
  assert.equal(isTrendWin(2, -4.99), true);
  assert.equal(isTrendWin(0, -1), false, "收益必须 > 0");
  assert.equal(isTrendWin(2, -5), false, "回撤必须 > -5（-5 不命中）");
  assert.equal(isTrendWin(2, -6), false);
  assert.equal(isTrendWin(2, null), false, "NULL 回撤不算命中");
  assert.equal(isTrendWin(null, -1), false, "NULL 收益不算命中");

  const rows = [
    trendRow({
      code: "A",
      trade_date: "2026-08-03",
      strict_max_return_5d: 6,
      strict_max_drawdown_5d: -2,
      max_return_5d: 5,
      max_drawdown_5d: -2,
    }),
    trendRow({
      code: "B",
      trade_date: "2026-08-03",
      strict_max_return_5d: 3,
      strict_max_drawdown_5d: -5,
      max_return_5d: 3,
      max_drawdown_5d: -5,
    }),
    trendRow({
      code: "C",
      trade_date: "2026-08-04",
      strict_max_return_5d: 4,
      strict_max_drawdown_5d: -6,
      max_return_5d: 4,
      max_drawdown_5d: -6,
    }),
    trendRow({
      code: "D",
      trade_date: "2026-08-04",
      strict_max_return_5d: 2,
      strict_max_drawdown_5d: null,
      max_return_5d: 2,
      max_drawdown_5d: null,
    }),
    trendRow({
      code: "E",
      trade_date: "2026-08-05",
      strict_review_status: "partial",
      strict_review_reason: "partial_missing_bars",
      strict_max_return_5d: 9,
      strict_max_drawdown_5d: -1,
    }),
    trendRow({
      code: "F",
      trade_date: "2026-08-05",
      strict_review_status: "completed",
      strict_review_reason: "partial_window",
      strict_max_return_5d: 9,
      strict_max_drawdown_5d: -1,
    }),
    trendRow({
      code: "G",
      trade_date: "2026-08-06",
      strict_review_status: null,
      strict_review_reason: null,
      strict_reviewed: false,
      derived_status: "pending_recompute",
      strict_max_return_5d: null,
      strict_max_drawdown_5d: null,
      review_status: "completed",
      max_return_5d: 8,
      max_drawdown_5d: -1,
    }),
    trendRow({
      code: "H",
      trade_date: "2026-08-06",
      strict_review_status: "pending",
      strict_review_reason: null,
      derived_status: "pending",
      strict_max_return_5d: null,
      strict_max_drawdown_5d: null,
      strict_reviewed: true,
    }),
  ];
  assert.equal(isMatureDragon(rows[0], "strict"), true);
  assert.equal(isMatureDragon(rows[4], "strict"), false, "partial 不进严格成熟");
  assert.equal(isMatureDragon(rows[5], "strict"), false, "completed+partial_reason 也不进严格成熟");
  assert.equal(isMatureDragon(rows[6], "loose"), false, "宽松需与严格成熟交集");
  assert.equal(isMatureDragon(rows[2], "strict"), true, "回撤 -6 仍是成熟样本（只是不算命中）");

  const strictWeek = computeSelectionTrend(rows, "strict", "week");
  const week1 = strictWeek.find((point) => point.key === "2026-08-03");
  assert.equal(week1.totalRows, 8);
  // A 命中；B(回撤 -5)/C(-6)/D(null) 不命中；E/F 部分排除；G/H 未成熟
  assert.equal(week1.matureCount, 4);
  assert.equal(week1.winCount, 1);
  assert.equal(week1.winRatePct, 25);
  assert.equal(week1.partialCount, 2);
  assert.equal(week1.pendingRecomputeCount, 1);
  assert.equal(week1.pendingCount, 1);
  assert.equal(week1.avgDrawdownPct, (-2 - 5 - 6) / 3, "回撤均值只用非空成熟样本");
  assert.equal(week1.avgReturnCount, 4);

  const looseWeek = computeSelectionTrend(rows, "loose", "week");
  const loose1 = looseWeek.find((point) => point.key === "2026-08-03");
  // 宽松命中分母：宽松 completed ∩ 严格成熟；A 命中；G 宽松 completed 但严格未成熟 → 不进
  assert.equal(loose1.matureCount, 4);
  assert.equal(loose1.winCount, 1);
  assert.equal(loose1.winRatePct, 25);
  // 均最大潜在涨幅分母按后端：宽松 completed（含 G 的 max_return_5d=8 等）
  const looseReturnValues = rows
    .filter((row) => row.review_status === "completed")
    .map((row) => row.max_return_5d)
    .filter((value) => value != null);
  assert.equal(loose1.avgReturnCount, looseReturnValues.length);
  assert.equal(
    Number(loose1.avgReturnPct.toFixed(4)),
    Number((looseReturnValues.reduce((a, b) => a + b, 0) / looseReturnValues.length).toFixed(4))
  );

  // 全部零/亏损样本不得伪造命中
  const onlyNegative = computeSelectionTrend(
    [trendRow({ strict_max_return_5d: -1, strict_max_drawdown_5d: -2 })],
    "strict",
    "month"
  );
  assert.equal(onlyNegative[0].winRatePct, 0);
  assert.equal(onlyNegative[0].winCount, 0);

  const filtered = filterByTrendPeriod(rows, "2026-08", "month");
  assert.equal(filtered.length, rows.length);
  const filteredWeek = filterByTrendPeriod(rows, week1.key, "week");
  assert.equal(filteredWeek.length, 8);
});

test("选股状态：默认 completed、派生状态回退与严格/宽松规范化", () => {
  assert.equal(DEFAULT_DRAGON_STATUS, "completed");
  assert.equal(normalizeDragonStatus(undefined, "strict"), "completed");
  assert.equal(normalizeDragonStatus("", "strict"), "", "显式全部状态必须保留");
  assert.equal(normalizeDragonStatus("unknown-status", "strict"), "completed");
  assert.equal(normalizeDragonStatus("pending_recompute", "strict"), "pending_recompute");
  assert.equal(
    normalizeDragonStatus("pending_recompute", "loose"),
    "",
    "宽松口径不支持严格专属状态，回退全部状态"
  );
  const rows = [
    trendRow({ derived_status: "completed", review_status: "pending" }),
    trendRow({ derived_status: "partial", review_status: "completed" }),
    trendRow({ derived_status: null, review_status: "completed" }),
    trendRow({ derived_status: "pending_recompute", review_status: "completed" }),
  ];
  assert.equal(displayStatus(rows[0]), "completed", "derived_status 是精确真源");
  assert.equal(displayStatus(rows[2]), "completed", "缺 derived_status 回退 review_status");
  assert.equal(filterDragonsByStatus(rows, "").length, 4);
  assert.equal(filterDragonsByStatus(rows, "completed").length, 2);
  assert.equal(filterDragonsByStatus(rows, "pending_recompute").length, 1);
  assert.equal(dragonStatusLabel("completed"), "已完成");
  assert.equal(dragonStatusLabel(""), "全部状态");
});

test("选股窗口：固定 1/3/5、非主窗口指标隔离与缺主窗口数据仍可看 1 日", () => {
  const group = (by, extra = {}) => ({
    samples: 20,
    valid: 15,
    stocks: 10,
    days: 8,
    mean_net_return_pct: 1,
    median_net_return_pct: 0.5,
    date_equal_mean_return_pct: 0.8,
    win_rate: 0.5,
    mean_max_opportunity_pct: 3,
    missed_opportunity_rate: 0.2,
    by_horizon: by,
    ...extra,
  });
  const quality = {
    status: "ok",
    reason: null,
    evaluation_version: "v1",
    universe: "raw",
    sample_unit: "stock_day",
    date_from: "2026-07-01",
    date_to: "2026-08-31",
    as_of: "2026-09-01",
    window: { entry_rule: "", exit_rule: "", hold_days: [], cost_bps: 13 },
    dedupe_rule: "",
    coverage: {
      days_with_scan: 8,
      raw_contributions: 60,
      canonical_candidates: 50,
      duplicate_contributions: 10,
      mature_samples: 45,
      by_horizon: {
        "1": { valid: 30, immature: 2, missing_exit_bar: 1 },
        "3": { valid: 25, immature: 5, missing_exit_bar: 2 },
        "5": { valid: 20, immature: 9, missing_exit_bar: 3 },
      },
      excluded: { immature: 9, entry_bar_invalid: 2, one_word_board_unfillable: 4 },
    },
    baseline: group({
      "1": { valid: 30, mean_net_return_pct: 1, win_rate: 0.5 },
      "3": { valid: 25, mean_net_return_pct: 2, win_rate: 0.6 },
      "5": { valid: 20, mean_net_return_pct: 3, win_rate: 0.7 },
    }),
    groups: {
      by_gate: {
        passed: group({
          "1": { valid: 10, mean_net_return_pct: 2, win_rate: 0.6 },
          "3": { valid: 9, mean_net_return_pct: 4, win_rate: 0.7 },
          "5": { valid: 8, mean_net_return_pct: 6, win_rate: 0.8 },
        }),
        rejected: group({
          "1": { valid: 5, mean_net_return_pct: -1, win_rate: 0.4 },
          "3": { valid: 4, mean_net_return_pct: 0, win_rate: 0.5 },
          "5": { valid: 3, mean_net_return_pct: 1, win_rate: 0.5 },
        }),
      },
      by_score_band: {},
      by_rank_band: {},
      by_first_repeat: {},
      by_scan_top_n: {},
    },
    diffs_vs_baseline: { passed: 2, rejected: -2 },
    spread: {
      pair: ["passed", "rejected"],
      basis: "mean_net_return_pct",
      value: 4,
      bootstrap: { status: "ok", low: 1, high: 7 },
    },
    coverage_gap: null,
    warnings: [],
    caveats: [],
  };
  // 即使后端 hold_days 缺失/异常也固定提供 1/3/5 切换
  assert.deepEqual(horizonOptions(quality), [1, 3, 5]);
  assert.equal(primaryHorizon(quality), 3);
  const oneDay = computeHorizonView(quality, 1);
  assert.equal(oneDay.baseline.valid, 30);
  assert.equal(oneDay.passed.valid, 10);
  assert.equal(oneDay.passed.winRatePct, 60);
  assert.equal(oneDay.passed.diffVsBaselinePct, 1);
  assert.equal(oneDay.rejected.diffVsBaselinePct, -2);
  assert.equal(oneDay.mainWindowExtra, null);
  assert.equal(oneDay.passed.missedOpportunityPct, null, "非主窗口不携带主窗口机会指标");
  assert.equal(oneDay.passed.avgMaxOpportunityPct, null);
  assert.equal(oneDay.isPrimary, false);
  assert.equal(oneDay.primary, 3);

  const threeDay = computeHorizonView(quality, 3);
  assert.equal(threeDay.passed.valid, 9);
  assert.equal(threeDay.passed.diffVsBaselinePct, 2);
  assert.equal(threeDay.mainWindowExtra.spreadValue, 4);
  assert.equal(threeDay.mainWindowExtra.spreadLow, 1);
  assert.equal(threeDay.passed.missedOpportunityPct, 20);
  assert.equal(threeDay.isPrimary, true);

  const fiveDay = computeHorizonView(quality, 5);
  assert.equal(fiveDay.passed.valid, 8);
  assert.equal(fiveDay.passed.winRatePct, 80);
  assert.equal(fiveDay.mainWindowExtra, null);

  // 5 日 0 样本但 1 日有效；非主窗口 selectable
  const sparse = {
    ...quality,
    status: "insufficient_data",
    reason: "no_mature_samples",
    coverage: {
      ...quality.coverage,
      by_horizon: { "1": { valid: 8 }, "3": { valid: 0 }, "5": { valid: 0 } },
    },
    baseline: group({
      "1": { valid: 8, mean_net_return_pct: 1.2, win_rate: 0.5 },
      "3": { valid: 0, mean_net_return_pct: null, win_rate: null },
      "5": { valid: 0, mean_net_return_pct: null, win_rate: null },
    }),
    groups: {
      ...quality.groups,
      by_gate: {
        passed: group({
          "1": { valid: 5, mean_net_return_pct: 2.1, win_rate: 0.6 },
          "3": { valid: 0, mean_net_return_pct: null, win_rate: null },
          "5": { valid: 0, mean_net_return_pct: null, win_rate: null },
        }),
      },
    },
  };
  assert.equal(computeHorizonView(sparse, 3).horizonHasData, false);
  const sparseOne = computeHorizonView(sparse, 1);
  assert.equal(sparseOne.horizonHasData, true);
  assert.equal(sparseOne.passed.valid, 5);
  const sparseFive = computeHorizonView(sparse, 5);
  assert.equal(sparseFive.horizonHasData, false);
  assert.equal(sparseFive.passed.valid, 0);
  assert.equal(sparseFive.passed.meanNetReturnPct, null);

  const noRejected = computeHorizonView(
    { ...quality, groups: { ...quality.groups, by_gate: { passed: quality.groups.by_gate.passed } } },
    3
  );
  assert.match(noRejected.coverageGap, /否决/);
});

test("实验报告：验证/测试/压力分栏，缺测保留真实原因与状态", () => {
  const report = {
    status: "evaluated",
    period: { date_from: "2026-07-01", date_to: "2026-09-30" },
    upstream: { candidate_universe_sha256: "f".repeat(64) },
    user_strategy_note: "用户策略不呈现无效内建卖出规则优化",
    selected: "variant_b",
    caveats: ["本地日线"],
    variants: {
      baseline: {
        label: "基线",
        status: "evaluated",
        validation: { total_return: 3, max_drawdown: -5, closed_count: 12 },
        test: { total_return: 1, max_drawdown: -4, closed_count: 10 },
        stress_test: { total_return: -1, max_drawdown: -6, closed_count: 10 },
      },
      variant_b: {
        label: "变体B",
        status: "evaluated",
        validation: { total_return: 9, max_drawdown: -6, closed_count: 15 },
        diff_vs_baseline_validation: 6,
        test: { status: "no_holdout", reason: "无独立测试期" },
        stress_test: { status: "insufficient_data", reason: "成本超限" },
        diff_vs_baseline_test: null,
      },
      same: { label: "无变化", status: "no_change", reason: "与基线相同" },
      weak: { label: "证据不足", status: "insufficient_evidence", reason: "不足" },
      factor_gate: {
        label: "因子门禁失败",
        status: "insufficient_data",
        reason: "factor_model_missing: 无冻结模型快照",
      },
    },
  };
  const view = buildExperimentReportView({
    id: 3,
    base_run_id: 2,
    created_at: "2026-10-01",
    experiment_version: "v3",
    status: "evaluated",
    request: {},
    report,
  });
  assert.equal(view.isUserStrategy, true);
  assert.equal(view.candidateUniverseSha256, "f".repeat(64));
  assert.equal(view.variants.length, 5);
  const baseline = view.variants.find((row) => row.name === "baseline");
  assert.equal(baseline.validation.totalReturn, 3);
  assert.equal(baseline.test.totalReturn, 1);
  assert.equal(baseline.stress.totalReturn, -1);
  const variant = view.variants.find((row) => row.name === "variant_b");
  assert.equal(variant.validation.diffVsBaseline, 6);
  assert.equal(variant.test.status, "unavailable");
  assert.equal(variant.test.reason, "无独立测试期");
  assert.equal(variant.test.totalReturn, null, "缺测试记录绝不回填验证收益");
  assert.equal(variant.test.diffVsBaseline, null);
  assert.equal(variant.stress.status, "unavailable");
  assert.equal(variant.stress.diffVsBaseline, null);
  assert.equal(variant.validation.diffVsBaseline, 6);
  const same = view.variants.find((row) => row.name === "same");
  assert.equal(same.test.status, "untested");
  assert.equal(same.test.totalReturn, null, "没有 test 字段标为未测试");
  assert.equal(same.test.reason, "与基线相同", "保留变体真实原因");
  assert.ok(same.flags.includes("参数与基线相同"));
  const weak = view.variants.find((row) => row.name === "weak");
  assert.ok(weak.flags.includes("证据不足"));
  assert.equal(weak.validation.reason, "不足", "缺阶段变体验证栏保留真实原因");
  assert.equal(weak.test.reason, "不足");
  const factorGate = view.variants.find((row) => row.name === "factor_gate");
  assert.equal(factorGate.test.status, "untested");
  assert.equal(factorGate.test.reason, "factor_model_missing: 无冻结模型快照");
  assert.equal(factorGate.validation.reason, "factor_model_missing: 无冻结模型快照");
  assert.ok(factorGate.flags.includes("数据不足"));

  const legacy = buildExperimentReportView({
    id: 1,
    base_run_id: 2,
    created_at: "2026-01-01",
    experiment_version: "v1",
    status: "evaluated",
    request: {},
    report: {
      status: "evaluated",
      period: { date_from: "2026-01-01", date_to: "2026-02-01" },
      variants: {
        baseline: { status: "evaluated", total_return: 5, max_drawdown: -2, closed_count: 8 },
      },
    },
  });
  assert.equal(legacy.isLegacyReport, true);
  assert.equal(legacy.variants[0].isHistoricalOnly, true);
  assert.equal(legacy.variants[0].legacy.totalReturn, 5);
  assert.equal(legacy.variants[0].test.totalReturn, null);
});
