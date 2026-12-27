import type { AccountRun, AccountSnapshot, AccountSummary } from "../../api/account";
import { StatCard } from "../../components/StatCard";
import {
  fmtDataQuality,
  fmtMoney,
  fmtPct,
  fmtStrategyName,
  pnlClass,
  pnlStatTone,
} from "../../lib/format";

function metaText(run: AccountRun | null, key: string): string | null {
  const meta = run?.run_meta || {};
  const value = meta[key];
  if (value == null || value === "") return null;
  if (Array.isArray(value)) return value.length ? value.join("、") : null;
  if (typeof value === "object") return null;
  return String(value);
}

/** 本段归因口径的中文说明：unknown/not_provided 必须明确展示，绝不填 0 冒充精确。 */
function contributionBasisLabel(
  basis:
    | "precise"
    | "period_pnl"
    | "legacy_approximation"
    | "unknown"
    | "not_provided"
    | undefined
): string {
  if (basis === "precise" || basis === "period_pnl") return "期初盯市价值（精确）";
  if (basis === "legacy_approximation") return "旧数据近似（不可精确归因）";
  if (basis === "not_provided") return "未提供本段归因口径";
  return "未知（旧数据缺期初估值 / 盯市价）";
}

export function AccountStats({
  run,
  latest,
  summary,
}: {
  run: AccountRun | null;
  latest: AccountSnapshot | null;
  summary?: AccountSummary | null;
}) {
  const returnPct = run?.total_return ?? null;
  const drawdown = run?.max_drawdown ?? null;
  const metrics = summary;
  const winBase =
    metrics?.closed_count != null && metrics?.win_rate != null
      ? `${metrics.wins}÷${metrics.closed_count} 已平仓`
      : `${run?.trade_count ?? 0} 笔交割`;
  const dataQualityRaw =
    metrics?.data_quality ?? metaText(run, "data_quality") ?? "";
  const dataQuality = fmtDataQuality(dataQualityRaw);
  const startEquity = metrics?.start_equity ?? run?.start_equity ?? run?.initial_cash;
  const fallbackDays = metaText(run, "fallback_days");
  const degraded = metaText(run, "priority_degraded");
  const expectancyBasis = contributionBasisLabel(metrics?.contribution_basis);
  const largestLoss = metrics?.largest_loss_amount ?? null;

  return (
    <div className="grid gap-3">
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
        <StatCard
          label="本段起点权益"
          value={fmtMoney(startEquity)}
          tone="muted"
          sub={run?.base_run_id ? `续算自 #${run.base_run_id}` : "全量回测"}
        />
        <StatCard
          label="当前权益"
          value={fmtMoney(latest?.total_equity ?? run?.final_equity)}
          sub={latest ? `快照 ${latest.trade_date}` : undefined}
        />
        <StatCard
          label="累计收益"
          value={fmtPct(returnPct)}
          tone={pnlStatTone(returnPct)}
          sub={run ? `${run.date_from} ~ ${run.date_to}` : undefined}
        />
        <StatCard label="最大回撤" value={fmtPct(drawdown)} tone={pnlStatTone(drawdown)} />
        <StatCard
          label="胜率（持仓生命周期）"
          value={metrics?.win_rate != null ? `${metrics.win_rate.toFixed(1)}%` : run?.win_rate != null ? `${run.win_rate.toFixed(1)}%` : "—"}
          sub={winBase}
        />
        <StatCard
          label="未平仓"
          value={metrics ? `${metrics.open_count}` : "—"}
          sub={metrics ? `已实现 ${fmtMoney(metrics.realized_amount)} · 未实现 ${fmtMoney(metrics.unrealized_amount)}` : "旧批次无明细"}
        />
      </div>

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
        <StatCard
          label="平均盈利 / 亏损"
          value={
            metrics ? (
              <span className="num">
                <span className={pnlClass(metrics.avg_win_pct)}>
                  {fmtPct(metrics.avg_win_pct)}
                </span>
                <span className="text-ink-3"> / </span>
                <span className={pnlClass(metrics.avg_loss_pct)}>
                  {fmtPct(metrics.avg_loss_pct)}
                </span>
              </span>
            ) : (
              "—"
            )
          }
        />
        <StatCard
          label="净盈亏比（金额）"
          value={
            metrics
              ? metrics.net_profit_ratio != null
                ? metrics.net_profit_ratio.toFixed(2)
                : "不可算"
              : "—"
          }
          sub="全赢/全亏或未知时为不可计算"
        />
        <StatCard
          label="本段已知批次平均盈亏"
          value={fmtMoney(metrics?.expectancy_amount ?? null)}
          sub={`含未平仓/部分卖出；${expectancyBasis}`}
        />
        <StatCard label="费用合计" value={fmtMoney(metrics?.fees ?? null)} />
        <StatCard
          label={
            largestLoss != null && largestLoss >= 0
              ? "最小批次盈亏（非亏损）"
              : "最大单笔亏损"
          }
          value={fmtMoney(largestLoss)}
          tone={pnlStatTone(largestLoss)}
          sub={
            largestLoss == null
              ? "本段金额缺失，不判亏损"
              : largestLoss < 0
                ? "本段已知批次中最负金额"
                : "最小金额非负，不称最大亏损"
          }
        />
        <StatCard
          label="Sharpe"
          value={
            metrics
              ? metrics.sharpe != null
                ? metrics.sharpe.toFixed(2)
                : "不可算"
              : "—"
          }
          sub="日频年化；样本 < 2 或零波动不可算"
        />
      </div>

      <div className="rounded-lg border border-hairline px-3.5 py-2.5 text-caption text-ink-2">
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          <span title={dataQualityRaw || undefined}>数据质量：{dataQuality}</span>
          <span title={run?.strategy_name ?? undefined}>
            策略：{fmtStrategyName(run?.strategy_name)}
          </span>
          {fallbackDays ? <span>候选池回退：{fallbackDays} 天</span> : null}
          {metaText(run, "ranking_mode") ? (
            <span>排序：{metaText(run, "ranking_mode")}</span>
          ) : null}
          <span>
            本段贡献基准：{contributionBasisLabel(metrics?.contribution_basis)}
          </span>
        </div>
        {degraded ? (
          <div className="mt-1 text-ink-3">降级原因：{degraded}</div>
        ) : null}
      </div>
    </div>
  );
}
