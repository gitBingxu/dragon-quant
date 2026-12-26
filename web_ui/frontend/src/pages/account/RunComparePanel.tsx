import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  fetchAccountSnapshots,
  fetchAccountSummary,
  type AccountRun,
  type AccountSnapshot,
  type AccountSummary,
} from "../../api/account";
import { IconAlert } from "../../components/icons-extra";
import { compareAccountRuns } from "../../lib/accountCompute";
import { fmtDataQuality, fmtMoney, fmtPct } from "../../lib/format";

function runLabel(run: AccountRun): string {
  return `${run.display_name || run.strategy_name}（#${run.id} · ${run.date_from} ~ ${run.date_to}）`;
}

const FEE_LABELS: Record<string, string> = {
  buy_slippage: "买入滑点",
  sell_slippage: "卖出滑点",
  commission_rate: "佣金率",
  stamp_tax_rate: "印花税率",
  min_commission: "最低佣金",
  transfer_fee_rate: "过户费率",
  fee_bps: "费用基点",
  fee_assumption: "费用假设",
};

function displayFeeAssumption(raw: string | null): string {
  if (!raw) return "未提供";
  try {
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    const parts = Object.entries(parsed).map(([key, value]) => {
      const label = FEE_LABELS[key] ?? key;
      if (value && typeof value === "object") {
        return `${label}：${displayFeeAssumption(JSON.stringify(value))}`;
      }
      return `${label} ${String(value)}`;
    });
    return parts.join(" · ") || "未提供";
  } catch {
    return raw;
  }
}

export function RunComparePanel({
  currentRun,
  currentSummary,
  currentSnapshots,
  runs,
  compareId,
  onChangeCompare,
}: {
  currentRun: AccountRun | null;
  currentSummary: AccountSummary | null;
  currentSnapshots: AccountSnapshot[];
  runs: AccountRun[];
  compareId: number | null;
  onChangeCompare: (id: number | null) => void;
}) {
  const [otherSummary, setOtherSummary] = useState<AccountSummary | null>(null);
  const [otherSnapshots, setOtherSnapshots] = useState<AccountSnapshot[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const seq = useRef(0);

  const candidates = useMemo(
    () => runs.filter((run) => run.id !== currentRun?.id),
    [runs, currentRun]
  );
  const otherRun = useMemo(
    () => runs.find((run) => run.id === compareId) ?? null,
    [runs, compareId]
  );
  const stale =
    compareId != null &&
    (compareId === currentRun?.id || !runs.some((run) => run.id === compareId));

  useEffect(() => {
    setOtherSummary(null);
    setOtherSnapshots([]);
    setError(null);
    if (compareId == null || !otherRun) {
      setLoading(false);
      return;
    }
    const requestId = ++seq.current;
    setLoading(true);
    Promise.allSettled([
      fetchAccountSummary(compareId),
      fetchAccountSnapshots(compareId),
    ])
      .then(([summaryResult, snapshotResult]) => {
        if (seq.current !== requestId) return;
        const failures: string[] = [];
        if (summaryResult.status === "fulfilled") {
          setOtherSummary(summaryResult.value.data || null);
        } else {
          failures.push("收益摘要");
          setOtherSummary(null);
        }
        if (snapshotResult.status === "fulfilled") {
          setOtherSnapshots(snapshotResult.value.data || []);
        } else {
          failures.push("权益快照");
          setOtherSnapshots([]);
        }
        setError(failures.length ? `对比批次读取失败：${failures.join("、")}` : null);
      })
      .finally(() => {
        if (seq.current === requestId) setLoading(false);
      });
  }, [compareId, otherRun, reloadToken]);

  const loadRetry = useCallback(() => setReloadToken((n) => n + 1), []);
  const comparison = useMemo(
    () =>
      compareAccountRuns(
        currentRun,
        currentSummary,
        currentSnapshots,
        otherRun,
        otherSummary,
        otherSnapshots
      ),
    [currentRun, currentSummary, currentSnapshots, otherRun, otherSummary, otherSnapshots]
  );


  return (
    <section className="panel" aria-label="历史批次对比">
      <header className="panel-head flex-wrap">
        <div className="min-w-0">
          <h2 className="panel-title">历史批次对比</h2>
          <p className="panel-desc">
            手选第二条历史回测并列查看区间、日期覆盖、起始状态、费用、行情质量、版本与参数差异；
            只在可核实同口径时给差值。历史对比不能证明参数变化造成收益变化。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="field min-w-[240px]">
            <span className="field-label">对比批次</span>
            <select
              className="select"
              value={compareId ?? ""}
              onChange={(event) => {
                const raw = event.currentTarget.value;
                onChangeCompare(raw ? Number(raw) : null);
              }}
            >
              <option value="">不选择</option>
              {candidates.map((run) => (
                <option key={run.id} value={run.id}>
                  {runLabel(run)}
                </option>
              ))}
            </select>
          </label>
          {compareId != null ? (
            <button
              type="button"
              className="btn btn-subtle btn-sm"
              onClick={() => onChangeCompare(null)}
            >
              清除对比
            </button>
          ) : null}
        </div>
      </header>
      <div className="panel-body grid gap-3">
        {stale ? (
          <div className="rounded-lg border border-warning-line bg-warning-soft px-3.5 py-2.5 text-body text-warning">
            对比批次{compareId > 0 ? ` #${compareId}` : "链接参数"} 不存在、已删除或与当前批次相同；不会静默替换为其他批次。
            <button
              type="button"
              className="btn btn-ghost btn-sm ml-2"
              onClick={() => onChangeCompare(null)}
            >
              清除对比
            </button>
          </div>
        ) : compareId == null ? (
          <p className="text-body text-ink-3">
            尚未选择第二条历史回测。只会按需加载所选对比批次，不会遍历拉取全部记录详情。
          </p>
        ) : loading ? (
          <p className="text-body text-ink-2">正在加载对比批次 #{compareId}…</p>
        ) : error ? (
          <div className="alert-danger flex flex-wrap items-center justify-between gap-2 rounded-lg px-3.5 py-2.5 text-body">
            <span className="inline-flex items-center gap-2">
              <IconAlert size={15} />
              {error}
            </span>
            <button type="button" className="btn btn-ghost btn-sm" onClick={loadRetry}>
              重试
            </button>
          </div>
        ) : otherRun ? (
          <>
            <div className="grid gap-3 lg:grid-cols-2">
              {[
                {
                  title: "当前批次",
                  run: currentRun,
                  summary: currentSummary,
                  snapshots: currentSnapshots,
                  side: comparison.current,
                },
                {
                  title: "对比批次",
                  run: otherRun,
                  summary: otherSummary,
                  snapshots: otherSnapshots,
                  side: comparison.other,
                },
              ].map((item) => (
                <div
                  key={item.title}
                  className="rounded-lg border border-hairline bg-raise px-3.5 py-3"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-body font-semibold text-ink">{item.title}</span>
                    <span className="num text-caption text-ink-3">
                      #{item.run?.id ?? "—"}
                    </span>
                  </div>
                  <div className="mt-2 grid grid-cols-2 gap-x-4 gap-y-2 text-caption">
                    <CompareField
                      label="区间"
                      value={
                        item.run
                          ? `${item.run.date_from} ~ ${item.run.date_to}`
                          : "—"
                      }
                    />
                    <CompareField
                      label="日期覆盖 / 快照"
                      value={
                        item.side.snapshotDates.length
                          ? `${item.side.snapshotDates.length} 日（${
                              item.side.snapshotDates[0]
                            } ~ ${
                              item.side.snapshotDates[
                                item.side.snapshotDates.length - 1
                              ]
                            }）`
                          : "未提供快照日期"
                      }
                    />
                    <CompareField
                      label="起始状态（继承仓）"
                      value={`${item.side.startStateLabel} · ${item.side.runType}${
                        item.side.baseRunId ? ` · 基准 #${item.side.baseRunId}` : ""
                      } · 起点 ${fmtMoney(item.side.startEquity)}`}
                    />
                    <CompareField
                      label="费用（实际）"
                      value={
                        item.summary?.fees != null
                          ? fmtMoney(item.summary.fees)
                          : "未提供"
                      }
                    />
                    <CompareField
                      label="费用假设"
                      value={displayFeeAssumption(item.side.feeAssumption)}
                    />
                    <CompareField
                      label="行情质量"
                      value={fmtDataQuality(item.side.dataQuality)}
                    />
                    <CompareField
                      label="冻结版本身份"
                      value={
                        item.side.version ?? "未提供（缺 run_meta.strategy_ref）"
                      }
                    />
                    <CompareField
                      label="累计收益 / 回撤"
                      value={`${fmtPct(item.side.totalReturn)} / ${fmtPct(
                        item.side.maxDrawdown
                      )}`}
                    />
                    <CompareField
                      label="已平仓"
                      value={
                        item.side.closedCount == null
                          ? "—"
                          : `${item.side.closedCount} 笔`
                      }
                    />
                  </div>
                </div>
              ))}
            </div>

            <div className="flex flex-wrap items-center gap-2 text-caption">
              {comparison.comparable ? (
                <span className="rounded-md border border-positive-line bg-positive-soft px-2.5 py-1 text-positive-text">
                  可核实同口径：仅差值列参考
                </span>
              ) : (
                <span className="rounded-md border border-warning-line bg-warning-soft px-2.5 py-1 text-warning">
                  条件未确认或不同，仅并列展示
                </span>
              )}
              {comparison.reasons.map((reason) => (
                <span key={reason} className="text-ink-2">
                  · {reason}
                </span>
              ))}
            </div>

            <div className="dt-wrap rounded-lg border border-hairline">
              <table className="dt" style={{ minWidth: 720 }}>
                <thead>
                  <tr>
                    <th>指标</th>
                    <th className="text-right">当前批次</th>
                    <th className="text-right">对比批次</th>
                    <th className="text-right">差值（同口径才计算）</th>
                  </tr>
                </thead>
                <tbody>
                  {comparison.differences.map((item) => (
                    <tr key={item.field}>
                      <td>{item.field}</td>
                      <td className="num text-right">{item.current}</td>
                      <td className="num text-right">{item.other}</td>
                      <td className="num text-right">
                        {item.difference ?? "—"}
                      </td>
                    </tr>
                  ))}
                  <tr>
                    <td>参数差异键</td>
                    <td colSpan={3} className="text-caption text-ink-2">
                      {comparison.warnings.find((line) => line.startsWith("参数差异键"))
                        ?.replace("参数差异键：", "") ?? "未发现参数键差异（仍需核对版本）"}
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>

            <div className="grid gap-1 text-caption text-ink-3">
              {comparison.warnings.map((warning) => (
                <span key={warning}>· {warning}</span>
              ))}
            </div>
          </>
        ) : null}
      </div>
    </section>
  );
}

function CompareField({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <div className="text-ink-3">{label}</div>
      <div className="num mt-0.5 break-words text-body text-ink">{value}</div>
    </div>
  );
}
