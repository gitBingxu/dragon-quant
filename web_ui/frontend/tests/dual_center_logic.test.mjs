// 前端纯展示/交互助手回归（Node 24 --experimental-strip-types，零第三方依赖）。
// 业务统计（选股窗口差值/趋势、账户月度/回撤/基准/分组/贡献/比较/配对）
// 已迁移到 Python 共享用例; 对应边界见 dragon_quant/tests/test_research_analysis.py。
import test from "node:test";
import assert from "node:assert/strict";

import {
  filterEvents,
  filterPositions,
  filterTrades,
} from "../src/lib/accountCompute.ts";
import {
  filterByTrendPeriod,
  horizonOptions,
  periodFilterLabel,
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
    { derived_status: "completed", review_status: "pending" },
    { derived_status: "partial", review_status: "completed" },
    { derived_status: null, review_status: "completed" },
    { derived_status: "pending_recompute", review_status: "completed" },
  ];
  assert.equal(displayStatus(rows[0]), "completed", "derived_status 是精确真源");
  assert.equal(displayStatus(rows[2]), "completed", "缺 derived_status 回退 review_status");
  assert.equal(filterDragonsByStatus(rows, "").length, 4);
  assert.equal(filterDragonsByStatus(rows, "completed").length, 2);
  assert.equal(filterDragonsByStatus(rows, "pending_recompute").length, 1);
  assert.equal(dragonStatusLabel("completed"), "已完成");
  assert.equal(dragonStatusLabel(""), "全部状态");
});

test("局部明细筛选：交割/持仓/事件保持纯 UI 过滤语义", () => {
  const positions = [
    { code: "600001", entry_date: "2026-01-02", exit_date: "2026-02-01",
      entry_reason_code: "buy_open_ma5_pullback", exit_reason_code: "hard_stop_loss" },
    { code: "600002", entry_date: "2026-01-10", exit_date: "2026-01-15",
      entry_reason_code: "buy_dragon_comeback", exit_reason_code: "trailing_take_profit" },
  ];
  assert.equal(filterPositions(positions, { dateFrom: "2026-01-05", dateTo: "2026-01-08" }).length, 1);
  assert.equal(filterPositions(positions, { buyReason: "buy_dragon_comeback" }).length, 1);
  assert.equal(filterPositions(positions, { reason: "trailing_take_profit" }).length, 1);
  const trades = [
    { trade_date: "2026-01-02", code: "600001", side: "BUY", reason_code: "buy_a" },
    { trade_date: "2026-01-05", code: "600001", side: "SELL", reason_code: "hard_stop_loss" },
  ];
  assert.equal(filterTrades(trades, { side: "SELL" }).length, 1);
  assert.equal(filterTrades(trades, { dateFrom: "2026-01-03" }).length, 1);
  const events = [
    { event_date: "2026-01-02", code: "600001" },
    { event_date: "2026-01-05", code: "600002" },
  ];
  assert.equal(filterEvents(events, { code: "600002" }).length, 1);
});

test("选股展示：服务端窗口选项与局部期间筛选", () => {
  assert.deepEqual(horizonOptions(null), [1, 3, 5]);
  assert.equal(primaryHorizon(null), 3);
  assert.deepEqual(horizonOptions({ horizon_options: [1, 3, 5], primary_horizon: 3 }), [1, 3, 5]);
  assert.equal(primaryHorizon({ primary_horizon: 3 }), 3);
  const rows = [
    { trade_date: "2026-08-03", code: "A" },
    { trade_date: "2026-08-04", code: "B" },
    { trade_date: "2026-08-10", code: "C" },
  ];
  assert.equal(filterByTrendPeriod(rows, "2026-08-03", "week").length, 2);
  assert.equal(filterByTrendPeriod(rows, "2026-08", "month").length, 3);
  assert.equal(periodFilterLabel("2026-08", "month"), "2026-08 月");
  assert.equal(periodFilterLabel("2026-08-03", "week"), "2026-08-03 起始周");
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
  const same = view.variants.find((row) => row.name === "same");
  assert.equal(same.test.status, "untested");
  assert.equal(same.test.totalReturn, null, "没有 test 字段标为未测试");
  assert.equal(same.test.reason, "与基线相同", "保留变体真实原因");
  assert.ok(same.flags.includes("参数与基线相同"));
  const weak = view.variants.find((row) => row.name === "weak");
  assert.ok(weak.flags.includes("证据不足"));
  assert.equal(weak.validation.reason, "不足");
  assert.equal(weak.test.reason, "不足");
  const factorGate = view.variants.find((row) => row.name === "factor_gate");
  assert.equal(factorGate.test.status, "untested");
  assert.equal(factorGate.test.reason, "factor_model_missing: 无冻结模型快照");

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
});
