// 账户对照实验报告的分阶段纯函数视图。
// 约束：验证 / 测试 / 压力各栏只读各自阶段；缺测试记录不回填验证期；
// 旧报告无明确分期时单列历史口径；用户策略不伪装内建卖出规则优化。

import type { AccountExperiment } from "../api/account";

export type PhaseName = "validation" | "test" | "stress_test";

export interface PhaseMetrics {
  phase: PhaseName;
  status: "evaluated" | "untested" | "unavailable";
  reason: string | null;
  totalReturn: number | null;
  maxDrawdown: number | null;
  sharpe: number | null;
  closedCount: number | null;
  fees: number | null;
  diffVsBaseline: number | null;
}

export interface VariantReportRow {
  name: string;
  label: string;
  status: string;
  reason: string | null;
  validation: PhaseMetrics;
  test: PhaseMetrics;
  stress: PhaseMetrics;
  legacy: {
    totalReturn: number | null;
    maxDrawdown: number | null;
    closedCount: number | null;
  } | null;
  isHistoricalOnly: boolean;
  flags: string[];
}

function finite(value: unknown): number | null {
  if (value == null || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function isEvaluatedBlock(block: unknown): block is Record<string, unknown> {
  if (!block || typeof block !== "object") return false;
  const record = block as Record<string, unknown>;
  if (typeof record.status === "string") return false;
  return (
    finite(record.total_return) != null ||
    finite(record.max_drawdown) != null ||
    finite(record.closed_count) != null
  );
}

function blockReason(block: unknown): string | null {
  if (!block || typeof block !== "object") return null;
  const record = block as Record<string, unknown>;
  if (typeof record.reason === "string" && record.reason) return record.reason;
  if (typeof record.status === "string" && record.status !== "evaluated") {
    if (record.status === "no_holdout") return "无独立测试期（样本不足）";
    if (record.status === "insufficient_data") return "数据不足";
    return record.status;
  }
  return null;
}

function phaseMetrics(
  entry: Record<string, unknown>,
  phase: PhaseName,
  fallback: "validation" | "test" | "stress_test" | null,
  rowReason: string | null = null
): PhaseMetrics {
  const raw = entry[phase] ?? (fallback ? entry[fallback] : undefined);
  const diffKey =
    phase === "validation"
      ? "diff_vs_baseline_validation"
      : phase === "test"
        ? "diff_vs_baseline_test"
        : null;
  const diff = diffKey ? finite(entry[diffKey]) : null;
  if (!raw) {
    // 验证期旧报告可能只有 train；测试/压力缺失不回填验证。
    if (phase === "validation" && entry.train && isEvaluatedBlock(entry.train)) {
      const train = entry.train;
      return {
        phase,
        status: "evaluated",
        reason: "旧报告仅有 train 区间",
        totalReturn: finite(train.total_return),
        maxDrawdown: finite(train.max_drawdown),
        sharpe: finite(train.sharpe),
        closedCount: finite(train.closed_count),
        fees: finite(train.fees),
        diffVsBaseline: diff,
      };
    }
    const missingReason =
      phase === "validation"
        ? "无验证期记录"
        : phase === "test"
          ? "未测试"
          : "未做压力测试";
    return {
      phase,
      status: "untested",
      // 保留变体级真实原因（样本不足/门禁失败/参数同基线等），不能被占位文案覆盖。
      reason: rowReason ?? missingReason,
      totalReturn: null,
      maxDrawdown: null,
      sharpe: null,
      closedCount: null,
      fees: null,
      diffVsBaseline: null,
    };
  }
  if (!isEvaluatedBlock(raw)) {
    return {
      phase,
      status: "unavailable",
      reason: blockReason(raw) ?? rowReason ?? "不可用",
      totalReturn: null,
      maxDrawdown: null,
      sharpe: null,
      closedCount: null,
      fees: null,
      diffVsBaseline: phase === "stress_test" ? null : diff,
    };
  }
  const record = raw as Record<string, unknown>;
  return {
    phase,
    status: "evaluated",
    reason: blockReason(record) ?? blockReason(entry) ?? rowReason ?? null,
    totalReturn: finite(record.total_return),
    maxDrawdown: finite(record.max_drawdown),
    sharpe: finite(record.sharpe),
    closedCount: finite(record.closed_count),
    fees: finite(record.fees),
    diffVsBaseline: phase === "stress_test" ? null : diff,
  };
}

export interface ExperimentReportView {
  status: string;
  reportId: number | null;
  experimentVersion: string | null;
  createdAt: string | null;
  periodFrom: string | null;
  periodTo: string | null;
  candidateUniverseSha256: string | null;
  userStrategyNote: string | null;
  isUserStrategy: boolean;
  isLegacyReport: boolean;
  selected: string | null;
  caveats: string[];
  limitations: string[];
  variants: VariantReportRow[];
}

export function buildExperimentReportView(
  experiment: AccountExperiment | null
): ExperimentReportView | null {
  if (!experiment) return null;
  const report = (experiment.report || {}) as Record<string, unknown>;
  const period = (report.period || {}) as Record<string, unknown>;
  const upstream = (report.upstream || {}) as Record<string, unknown>;
  const frozen = (report.frozen || {}) as Record<string, unknown>;
  const strategyRef = (frozen.strategy_ref || {}) as Record<string, unknown>;
  const variantsRaw = (report.variants || {}) as Record<
    string,
    Record<string, unknown>
  >;
  const variants: VariantReportRow[] = Object.entries(variantsRaw).map(
    ([name, entry]) => {
      const record = entry || {};
      const status = String(record.status ?? "unknown");
      const reason =
        typeof record.reason === "string" && record.reason ? record.reason : null;
      const validation = phaseMetrics(record, "validation", null, reason);
      const test = phaseMetrics(record, "test", null, reason);
      const stress = phaseMetrics(record, "stress_test", null, reason);
      const hasStructuredPhases = Boolean(
        record.validation || record.test || record.stress_test || record.train
      );
      const legacyRaw = !hasStructuredPhases
        ? ((record.all || record) as Record<string, unknown>)
        : null;
      const legacy =
        legacyRaw &&
        (finite(legacyRaw.total_return) != null ||
          finite(legacyRaw.max_drawdown) != null ||
          finite(legacyRaw.closed_count) != null)
          ? {
              totalReturn: finite(legacyRaw.total_return),
              maxDrawdown: finite(legacyRaw.max_drawdown),
              closedCount: finite(legacyRaw.closed_count),
            }
          : null;
      const flags: string[] = [];
      if (status === "no_change") flags.push("参数与基线相同");
      if (status === "insufficient_evidence") flags.push("证据不足");
      if (status === "insufficient_data") flags.push("数据不足");
      if (test.status === "untested") flags.push("测试期未测");
      if (stress.status === "untested") flags.push("未做压力测试");
      if (legacy && !hasStructuredPhases) flags.push("历史口径");
      return {
        name,
        label:
          typeof record.label === "string" && record.label
            ? record.label
            : name,
        status,
        reason,
        validation,
        test,
        stress,
        legacy,
        isHistoricalOnly: Boolean(legacy && !hasStructuredPhases),
        flags,
      };
    }
  );
  const caveats = Array.isArray(report.caveats)
    ? report.caveats.map((item) => String(item))
    : [];
  const limitations: string[] = [];
  if (frozen.market_basis === "local_daily_bars_no_intraday" || !frozen.market_basis) {
    limitations.push("本地日线实验（无盘中分时），不代表原回测逐笔复现。");
  }
  if (report.split_seed_policy === "independent_restart_from_period_start") {
    limitations.push(
      "train / validation / test 各自从期初状态独立重启，不宣称跨区间连续持仓。"
    );
  }
  if (report.status === "insufficient_evidence" && typeof report.reason === "string") {
    limitations.push(`报告结论文本：${report.reason}`);
  }
  const userNote =
    typeof report.user_strategy_note === "string" && report.user_strategy_note
      ? report.user_strategy_note
      : null;
  const isUserStrategy = Boolean(
    userNote ||
      String(strategyRef.strategy_id ?? "").startsWith("user:")
  );
  const isLegacyReport = Boolean(
    variants.length > 0 &&
      variants.every((variant) => variant.isHistoricalOnly)
  );
  return {
    status: String(experiment.status ?? report.status ?? "unknown"),
    reportId: finite(experiment.id),
    experimentVersion:
      typeof experiment.experiment_version === "string"
        ? experiment.experiment_version
        : null,
    createdAt: typeof experiment.created_at === "string" ? experiment.created_at : null,
    periodFrom: typeof period.date_from === "string" ? period.date_from : null,
    periodTo: typeof period.date_to === "string" ? period.date_to : null,
    candidateUniverseSha256:
      typeof upstream.candidate_universe_sha256 === "string"
        ? upstream.candidate_universe_sha256
        : null,
    userStrategyNote: userNote,
    isUserStrategy,
    isLegacyReport,
    selected: typeof report.selected === "string" ? report.selected : null,
    caveats,
    limitations,
    variants,
  };
}

export function isUserStrategyRun(run: {
  strategy_name?: string | null;
  run_meta?: Record<string, unknown> | null;
}): boolean {
  if ((run.strategy_name || "").startsWith("user:")) return true;
  const ref = (run.run_meta || {}).strategy_ref;
  if (ref && typeof ref === "object") {
    const strategyId = (ref as Record<string, unknown>).strategy_id;
    if (typeof strategyId === "string" && strategyId.startsWith("user:")) return true;
  }
  return false;
}
